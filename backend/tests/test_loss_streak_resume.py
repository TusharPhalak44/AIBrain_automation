"""The losing-streak stop counts only losses closed after the operator resumes from HALTED."""
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.api.routes.settings import SettingsUpdateSchema, _apply_settings_update
from backend.app.core.clock_sync import now_utc
from backend.app.core.config import settings
from backend.app.core.risk_governor import RiskGovernor
from backend.app.db.models import AppSettings, RiskGovernorState, TradeLedger
from backend.app.db.session import init_db

PIDS = range(885001, 885020)


@pytest.fixture
def db():
    eng = create_engine(settings.mysql_database_uri)
    init_db(bind_engine=eng)
    s = sessionmaker(bind=eng)()
    st = s.query(AppSettings).filter_by(id=1).first()
    saved = (st.execution_mode, st.kill_switch_max_consecutive_losses, st.active_account_type)
    hidden = [t.id for t in s.query(TradeLedger).filter_by(account_type="DEMO", status="CLOSED")]
    if hidden:  # keep rows left by other tests out of the streak
        s.query(TradeLedger).filter(TradeLedger.id.in_(hidden)).update({"account_type": "PAPER"}, synchronize_session=False)
    s.query(RiskGovernorState).filter_by(account_type="DEMO").delete()
    st.kill_switch_max_consecutive_losses, st.active_account_type = 4, "DEMO"
    s.commit()
    yield s
    s.rollback()
    s.query(TradeLedger).filter(TradeLedger.position_id.in_(PIDS)).delete(synchronize_session=False)
    if hidden:
        s.query(TradeLedger).filter(TradeLedger.id.in_(hidden)).update({"account_type": "DEMO"}, synchronize_session=False)
    s.query(RiskGovernorState).filter_by(account_type="DEMO").delete()
    st.execution_mode, st.kill_switch_max_consecutive_losses, st.active_account_type = saved
    s.commit()
    s.close()
    eng.dispose()


def _losses(db, first_pid, count, last_closed):
    for i in range(count):
        closed = last_closed - timedelta(minutes=count - 1 - i)
        db.add(TradeLedger(
            account_type="DEMO", position_id=first_pid + i, order_ticket=first_pid + i, symbol="GBPUSD#",
            magic_number=1001, mode="SCALP", direction="BUY", status="CLOSED",
            lots=Decimal("0.01"), initial_lots=Decimal("0.01"), entry_price=Decimal("1.3"),
            sl=Decimal("1.29"), initial_sl=Decimal("1.29"), tp1=Decimal("1.32"), tp2=Decimal("1.33"),
            net_pnl=Decimal("-0.10"), exit_reason="SL_HIT",
            opened_at_utc=closed - timedelta(minutes=5), closed_at_utc=closed,
        ))
    db.commit()


def _check(db, now):
    return RiskGovernor().evaluate_kill_switches(db, mt5_connected=True, now_dt=now, daily_dd_pct_override=0.0)


def _set_mode(db, mode):
    _apply_settings_update(SettingsUpdateSchema(execution_mode=mode), db)
    return db.query(AppSettings).filter_by(id=1).first()


def test_resume_does_not_rehalt_on_old_losses_but_four_new_ones_do(db):
    now = now_utc()
    st = db.query(AppSettings).filter_by(id=1).first()
    st.execution_mode = "AUTO"
    db.commit()
    _losses(db, 885001, 4, now - timedelta(hours=6))
    assert _check(db, now)["type"] == "CONSECUTIVE_LOSS_KILL_SWITCH"

    assert _set_mode(db, "AUTO").execution_mode == "AUTO"
    later = now_utc() + timedelta(hours=1)
    assert _check(db, later)["tripped"] is False

    _losses(db, 885010, 3, later)
    assert _check(db, later)["tripped"] is False
    _losses(db, 885013, 1, later + timedelta(minutes=1))
    again = _check(db, later + timedelta(minutes=2))
    assert again["type"] == "CONSECUTIVE_LOSS_KILL_SWITCH"
    db.refresh(st)
    assert st.execution_mode == "HALTED"


def test_resume_keeps_the_running_four_hour_pause(db):
    now = now_utc()
    st = db.query(AppSettings).filter_by(id=1).first()
    st.execution_mode = "HALTED"
    db.commit()
    _losses(db, 885001, 4, now - timedelta(hours=1))
    _set_mode(db, "AUTO")

    gov = RiskGovernor()
    kw = dict(symbol="GBPUSD#", direction="BUY", mode="SCALP", proposed_risk_pct=0.0, proposed_risk_usd=0.0, account_type="DEMO")
    assert gov.evaluate_pre_trade(db, now_dt=now, **kw).code == "CONSECUTIVE_LOSS_PAUSED"
    after = gov.evaluate_pre_trade(db, now_dt=now + timedelta(hours=3, minutes=5), **kw)
    assert not after.code.startswith("CONSECUTIVE_LOSS")


def test_changing_mode_without_a_halt_does_not_clear_the_streak(db):
    now = now_utc()
    st = db.query(AppSettings).filter_by(id=1).first()
    st.execution_mode = "AUTO"
    db.commit()
    _losses(db, 885001, 4, now - timedelta(hours=1))
    _set_mode(db, "MONITOR")
    _set_mode(db, "AUTO")
    assert _check(db, now)["type"] == "CONSECUTIVE_LOSS_KILL_SWITCH"
