"""Risk baselines never hold row locks; the ledger follows the broker's stop; epoch scope; disabled pairs; test isolation."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.core.clock_sync import now_utc
from backend.app.core.config import settings
from backend.app.core.risk_governor import RiskGovernor, RiskGovernorConfig
from backend.app.db.epoch_utils import epoch_trade_filter
from backend.app.db.models import AppSettings, RiskGovernorState, TradeLedger
from backend.app.mt5_bridge import deal_reconciler as dr


def _trade(pid, status="OPEN", opened=None, closed=None, **kw):
    base = dict(
        account_type="DEMO", position_id=pid, order_ticket=pid, symbol="BTCUSD#", magic_number=1001, mode="SCALP",
        direction="SELL", status=status, lots=Decimal("0.02"), initial_lots=Decimal("0.02"),
        entry_price=Decimal("45866.65"), sl=Decimal("46110.09"), initial_sl=Decimal("46110.09"),
        tp1=Decimal("45536.72"), tp2=Decimal("45427.32"), opened_at_utc=opened or now_utc(), closed_at_utc=closed,
    )
    base.update(kw)
    return TradeLedger(**base)


def test_pytest_cannot_connect_to_the_live_database(test_engine):
    assert settings.MYSQL_DATABASE.startswith("xm_trading_v2_test")
    live = create_engine(f"{settings.mysql_base_uri.rstrip('/')}/xm_trading_v2")
    with pytest.raises(RuntimeError, match="SAFETY ABORT"):
        live.connect()


def test_new_equity_peak_is_saved_without_holding_a_row_lock(test_engine, db_session):
    cfg = RiskGovernorConfig.from_settings(db_session.query(AppSettings).filter_by(id=1).first())
    now, gov = now_utc(), RiskGovernor()
    db_session.query(RiskGovernorState).filter_by(account_type="DEMO").delete()
    db_session.commit()
    gov._get_or_create_state(db_session, "DEMO", 1000.0, cfg, now)
    db_session.commit()

    # The first session stays open, as a scan does while it waits for Gemini
    assert float(gov._get_or_create_state(db_session, "DEMO", 1010.0, cfg, now).peak_equity) == 1010.0
    other = sessionmaker(bind=test_engine)()
    try:
        other.connection().exec_driver_sql("SET innodb_lock_wait_timeout=1")
        row = other.query(RiskGovernorState).filter_by(account_type="DEMO").one()
        assert float(row.peak_equity) == 1010.0  # visible elsewhere although the first session never committed
        row.pause_reason = "x"
        other.commit()  # raised error 1205 before the fix
    finally:
        other.close()
        db_session.rollback()


def test_busy_baseline_row_never_blocks_the_check(test_engine, db_session):
    cfg = RiskGovernorConfig.from_settings(db_session.query(AppSettings).filter_by(id=1).first())
    now, gov = now_utc(), RiskGovernor()
    db_session.query(RiskGovernorState).filter_by(account_type="DEMO").delete()
    db_session.commit()
    gov._get_or_create_state(db_session, "DEMO", 1000.0, cfg, now)
    db_session.commit()
    holder = sessionmaker(bind=test_engine)()
    try:
        holder.query(RiskGovernorState).filter_by(account_type="DEMO").with_for_update().one()
        start = datetime.now()
        state = gov._get_or_create_state(db_session, "DEMO", 1020.0, cfg, now)
        assert (datetime.now() - start).total_seconds() < 5
        assert float(state.peak_equity) == 1020.0
    finally:
        holder.rollback()
        holder.close()
        db_session.rollback()
