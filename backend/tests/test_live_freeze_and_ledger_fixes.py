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


def _fake_broker(monkeypatch, positions, deals=()):
    mt5 = SimpleNamespace(
        terminal_info=lambda: True, orders_get=lambda: [], history_deals_get=lambda *a, **k: list(deals),
        positions_get=lambda ticket=None: [p for p in positions if ticket in (None, p.ticket)],
        DEAL_ENTRY_OUT=1, DEAL_ENTRY_INOUT=2,
    )
    monkeypatch.setitem(__import__("sys").modules, "MetaTrader5", mt5)
    monkeypatch.setattr(dr.mt5_actor, "execute_sync", lambda fn, *a, **k: fn())
    monkeypatch.setattr(dr, "compute_broker_offset_sec", lambda *a, **k: 0)


def test_ledger_follows_a_stop_moved_by_the_ea(db_session, monkeypatch):
    db_session.add(_trade(886001))
    db_session.commit()
    _fake_broker(monkeypatch, [SimpleNamespace(ticket=886001, volume=0.01, sl=45682.97, tp=0, comment="", symbol="BTCUSD")])
    dr.deal_reconciler.reconcile_open_and_submitting_sync(db=db_session)
    row = db_session.query(TradeLedger).filter_by(position_id=886001).one()
    assert (float(row.sl), float(row.initial_sl), row.status) == (45682.97, 46110.09, "PARTIAL_TP1")

    ts = int((now_utc() - timedelta(minutes=1)).timestamp())
    deal = dict(commission=0.0, swap=0.0, fee=0.0, time=ts, symbol="BTCUSD", position_id=886001)
    deals = [
        SimpleNamespace(entry=0, price=45866.65, profit=0.0, volume=0.02, reason=3, comment="", **deal),
        SimpleNamespace(entry=1, price=45499.85, profit=3.67, volume=0.01, reason=3, comment="", **deal),
        SimpleNamespace(entry=1, price=45557.05, profit=3.10, volume=0.01, reason=4, comment="[sl 45555.88]", **deal),
    ]
    _fake_broker(monkeypatch, [], deals)
    dr.deal_reconciler.reconcile_open_and_submitting_sync(db=db_session)
    db_session.refresh(row)
    assert (row.status, float(row.sl), float(row.initial_sl), float(row.net_pnl)) == ("CLOSED", 45555.88, 46110.09, 6.77)
    db_session.delete(row)
    db_session.commit()


@pytest.mark.parametrize("comment,expected", [("[sl 45555.88]", 45555.88), ("[tp 45427.32]", None), ("", None)])
def test_parse_broker_stop(comment, expected):
    assert dr.parse_broker_stop(comment) == expected


def test_current_epoch_leaves_out_old_cancelled_rows(db_session):
    reset = datetime(2026, 12, 21, 3, 31, tzinfo=timezone.utc)
    old, new = reset - timedelta(days=5), reset + timedelta(hours=1)
    db_session.add_all([
        _trade(886011, "CANCELLED", old), _trade(886012, "CANCELLED", new), _trade(886013, "OPEN", old),
        _trade(886014, "CLOSED", old, new), _trade(886015, "CLOSED", old, old),
    ])
    db_session.commit()
    q = db_session.query(TradeLedger).filter(TradeLedger.position_id.between(886011, 886015))
    assert {t.position_id for t in q.filter(epoch_trade_filter(reset))} == {886012, 886013, 886014}
    q.delete(synchronize_session=False)
    db_session.commit()


@pytest.mark.asyncio
async def test_disabled_pair_is_not_scanned_even_by_hand(db_session, monkeypatch):
    from backend.app.ai_brain import scheduler as sched_mod
    from backend.app.db.models import TradingPairBot

    async def boom(*a, **k):
        raise AssertionError("BRENTCash# must never reach packet building or Gemini")

    async def no_bars(*a, **k):
        return None

    monkeypatch.setattr(sched_mod.market_packet_compiler, "compile_market_packet", boom)
    monkeypatch.setattr(sched_mod.market_packet_compiler, "fetch_timeframe_bars", no_bars)
    monkeypatch.setattr(sched_mod, "is_symbol_trading_open", lambda *a, **k: True)
    from backend.app.core.instruments import SESSION_COMPATIBILITY_MATRIX

    monkeypatch.setitem(SESSION_COMPATIBILITY_MATRIX, "BRENTCash#", {"allowed_windows_utc": [], "disabled": True})
    pair = db_session.query(TradingPairBot).filter_by(symbol="BRENTCash#").one()
    pair.enabled = pair.scalp_enabled = pair.swing_enabled = True
    db_session.commit()
    sched = sched_mod.LiveIntervalScheduler()
    assert await sched.execute_pair_scan("BRENTCash#", db=db_session, bypass_circuit_breaker=True) is None


def test_invented_time_stop_names_map_to_the_real_one():
    from backend.app.strategy_factory.setup_dsl import normalize_dsl_setup

    raw = {
        "name": "Sweep scalp", "symbol": "XRPUSD#", "signal_tf": "M15", "mode": "SCALP", "session_window": "ALL", "entry_type": "MARKET",
        "htf_filter": "H4", "rationale": "Sweep and reclaim scalp", "entry_trigger": {"kind": "SWEEP_RECLAIM", "lookback": 15, "wick_ratio_min": 0.25},
        "filters": [], "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.5},
        "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.8, "partial_pct_at_tp1": 50},
        "exit_profile": {"trail_mode": "HWM_TIERS", "be_trigger_r": 0.8, "be_offset_r": 0.05, "timeout_bars": 24},
    }
    res = normalize_dsl_setup(raw)
    assert res.ok, res.error
    assert res.spec.exit_profile.time_stop_bars == 24
