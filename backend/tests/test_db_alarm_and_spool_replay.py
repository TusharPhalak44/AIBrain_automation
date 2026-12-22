"""One slow MySQL ping is not an outage, and a spool replay never rewrites a trade that is already closed."""
from decimal import Decimal

from backend.app.core.clock_sync import now_utc
from backend.app.core.watchdog import WatchdogService
from backend.app.db.models import TradeLedger
from backend.tests.test_live_freeze_and_ledger_fixes import _trade


def test_db_is_reported_lost_only_after_two_failed_pings_in_a_row():
    wd = WatchdogService()
    assert wd.update_db_health(False) is True  # one slow ping during a busy moment
    assert wd.update_db_health(True) is True
    assert wd.update_db_health(False) is True
    assert wd.update_db_health(False) is False  # a real outage
    assert wd.update_db_health(True) is True


def test_replay_leaves_closed_trades_alone_and_still_closes_open_ones(tmp_path, db_session):
    closed_row = _trade(987660001, status="CLOSED", closed=now_utc(), exit_price=Decimal("45102.76"),
                        net_pnl=Decimal("0.63"), exit_reason="TRAIL_SL", r_multiple=Decimal("0.06"))
    open_row = _trade(987660002, status="OPEN")
    db_session.add_all([closed_row, open_row])
    db_session.commit()
    wd = WatchdogService(spool_file=tmp_path / "spool.jsonl")
    for pid in (987660001, 987660002):
        wd.spool_closed_deal({"position_id": pid, "exit_price": 45000.0, "net_pnl": 9.99, "exit_reason": "SL_HIT",
                              "closed_at_utc": now_utc().isoformat()})
    try:
        assert wd.replay_spool_into_db(db_session) == 2
        db_session.expire_all()
        kept = db_session.query(TradeLedger).filter_by(position_id=987660001).one()
        assert (float(kept.net_pnl), kept.exit_reason, float(kept.r_multiple)) == (0.63, "TRAIL_SL", 0.06)
        now_closed = db_session.query(TradeLedger).filter_by(position_id=987660002).one()
        assert now_closed.status == "CLOSED" and float(now_closed.net_pnl) == 9.99
    finally:
        db_session.query(TradeLedger).filter(TradeLedger.position_id.in_([987660001, 987660002])).delete()
        db_session.commit()
