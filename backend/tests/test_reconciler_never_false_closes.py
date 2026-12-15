"""Reconciler must never mark a ledger row CLOSED while the broker still holds the position."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, TradeLedger
from backend.app.mt5_bridge.deal_reconciler import DealReconciler
from backend.tests.test_v5_phase1_foundations import _fake_mt5

TICKET = 99887766


def _seed(db):
    db.query(TradeLedger).filter_by(position_id=TICKET).delete(synchronize_session=False)
    st = db.query(AppSettings).filter_by(id=1).first()
    orig = st.active_account_type
    st.active_account_type = "DEMO"
    db.add(TradeLedger(account_type="DEMO", position_id=TICKET, order_ticket=TICKET, symbol="GOLD#",
                       magic_number=1001, mode="SCALP", direction="BUY", status="OPEN",
                       lots=Decimal("0.01"), initial_lots=Decimal("0.01"), entry_price=Decimal("2650"),
                       sl=Decimal("2640"), initial_sl=Decimal("2640"), tp1=Decimal("2665"), tp2=Decimal("2675"),
                       opened_at_utc=now_utc() - timedelta(hours=1)))
    db.commit()
    return st, orig


def _status(db):
    db.expire_all()
    return db.query(TradeLedger).filter_by(position_id=TICKET).first().status


def _cleanup(db, st, orig):
    db.query(TradeLedger).filter_by(position_id=TICKET).delete(synchronize_session=False)
    st.active_account_type = orig
    db.commit()


def test_positions_get_failure_skips_pass(db_session):
    st, orig = _seed(db_session)
    fake = _fake_mt5()
    fake.positions_get.return_value = None  # MT5 call failed
    fake.orders_get.return_value = []
    fake.history_deals_get.return_value = []
    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake}):
            rec = DealReconciler().reconcile_open_and_submitting_sync(db=db_session)
        assert rec["status"] == "SKIPPED"
        assert _status(db_session) == "OPEN"
    finally:
        _cleanup(db_session, st, orig)


def test_position_found_by_ticket_is_not_closed(db_session):
    st, orig = _seed(db_session)
    fake = _fake_mt5()
    # Bulk list misses it, direct ticket lookup still finds it
    fake.positions_get.side_effect = lambda *a, **k: [object()] if k.get("ticket") == TICKET else []
    fake.orders_get.return_value = []
    fake.history_deals_get.return_value = []
    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake}):
            DealReconciler().reconcile_open_and_submitting_sync(db=db_session)
        assert _status(db_session) == "OPEN"
    finally:
        _cleanup(db_session, st, orig)
