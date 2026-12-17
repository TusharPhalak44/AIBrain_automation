"""Regression tests for the Dec-2026 "no trades for 3 days" blocker fixes.

1. Drawdown kill switch ignores unreliable equity readings and needs two consecutive breaches.
2. Scheduler circuit breaker does not latch on a glitched equity reading, and persists every trip.
3. Gemini WAIT reports record which of the 5 gates failed.
4. Factory live evaluation never uses the still-forming candle.
5. EA heartbeat is read from the real PairChartBot files instead of being hard-coded OK.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from backend.app.ai_brain.gemini_supervisor import extract_wait_gate
from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.core.account_state import AccountSnapshot
from backend.app.core.risk_governor import risk_governor
from backend.app.core.watchdog import WatchdogService
from backend.app.db.models import (
    AppSettings,
    MT5AccountProfile,
    RiskGovernorState,
    SystemHealthEvent,
    TradeLedger,
    TradingPairBot,
)
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.strategy_factory.promotion_manager import drop_forming_bar


import pytest


@pytest.fixture(autouse=True)
def _restore_risk_limits():
    """Restore AppSettings risk limits these tests change, so nothing leaks into other test files."""
    from backend.app.db.session import SessionLocal

    fields = (
        "monthly_dd_limit_pct",
        "weekly_dd_limit_pct",
        "daily_dd_limit_pct",
        "kill_switch_max_consecutive_losses",
    )
    with SessionLocal() as db:
        st = db.query(AppSettings).filter_by(id=1).first()
        saved = {f: getattr(st, f) for f in fields} if st else {}
    yield
    with SessionLocal() as db:
        st = db.query(AppSettings).filter_by(id=1).first()
        if st is not None:
            for f, v in saved.items():
                setattr(st, f, v)
            db.commit()
    risk_governor.reset_breach_streaks()


def _snap(equity: float, source: str = "MT5_LIVE", stale: bool = False, login=None, now=None) -> AccountSnapshot:
    return AccountSnapshot(
        "DEMO", equity, equity, 0.0, equity, 0.0, source, now or datetime.now(timezone.utc), 0.0, stale, login
    )


def _prep_peak(db, peak: float, now: datetime) -> AppSettings:
    st = db.query(AppSettings).filter_by(id=1).first()
    st.execution_mode = "AUTO"
    st.active_account_type = "DEMO"
    st.monthly_dd_limit_pct = Decimal("8.00")
    st.weekly_dd_limit_pct = Decimal("50.00")
    st.daily_dd_limit_pct = Decimal("50.00")
    st.kill_switch_max_consecutive_losses = 999  # isolate from losses left by other tests
    db.query(RiskGovernorState).delete(synchronize_session=False)
    db.commit()
    risk_governor.sync_baselines(db, account_type="DEMO", current_equity=peak, now_dt=now)
    risk_governor.reset_breach_streaks()
    return st


def _cleanup_halt_events(db):
    db.query(SystemHealthEvent).filter(SystemHealthEvent.component.in_(["KILL_SWITCH", "CIRCUIT_BREAKER"])).delete(
        synchronize_session=False
    )
    db.commit()


def test_kill_switch_ignores_unreliable_equity_and_needs_two_breaches(db_session):
    now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
    st = _prep_peak(db_session, 10000.0, now)
    orig_limits = None
    try:
        # A DB-profile (non-live) reading 20% below peak must NOT halt.
        with patch.object(mt5_connector, "is_connected", False), patch(
            "backend.app.core.risk_governor.account_state_service.get_account_state",
            return_value=_snap(8000.0, source="DB_PROFILE", now=now),
        ):
            res = risk_governor.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=now)
        assert res["tripped"] is False
        db_session.refresh(st)
        assert st.execution_mode == "AUTO"

        # A zero-equity live reading must NOT halt either.
        with patch.object(mt5_connector, "is_connected", False), patch(
            "backend.app.core.risk_governor.account_state_service.get_account_state",
            return_value=_snap(0.0, now=now),
        ):
            assert risk_governor.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=now)["tripped"] is False

        # Glitched readings must not have moved the persisted peak.
        rg = db_session.query(RiskGovernorState).filter_by(account_type="DEMO").first()
        assert float(rg.peak_equity) == 10000.0

        # Reliable live reading: first breach is only observed, second consecutive breach halts.
        with patch.object(mt5_connector, "is_connected", False), patch(
            "backend.app.core.risk_governor.account_state_service.get_account_state",
            return_value=_snap(8000.0, now=now),
        ):
            first = risk_governor.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=now)
            assert first["tripped"] is False
            db_session.refresh(st)
            assert st.execution_mode == "AUTO"
            second = risk_governor.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=now + timedelta(seconds=5))
        assert second["tripped"] is True
        assert second["type"] == "MONTHLY_DD_KILL_SWITCH"
        db_session.refresh(st)
        assert st.execution_mode == "HALTED"

        ev = (
            db_session.query(SystemHealthEvent)
            .filter(SystemHealthEvent.component == "KILL_SWITCH")
            .order_by(SystemHealthEvent.id.desc())
            .first()
        )
        details = json.loads(ev.details_json)
        assert details["equity_snapshot"]["source"] == "MT5_LIVE"
        assert details["equity_snapshot"]["equity"] == 8000.0
        assert "peak_dd_pct" in details["metrics"]
    finally:
        st.execution_mode = "AUTO"
        db_session.commit()
        _cleanup_halt_events(db_session)


def test_kill_switch_breach_streak_resets_when_reading_recovers(db_session):
    now = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
    st = _prep_peak(db_session, 10000.0, now)
    try:
        with patch.object(mt5_connector, "is_connected", False), patch(
            "backend.app.core.risk_governor.account_state_service.get_account_state"
        ) as gas:
            gas.return_value = _snap(8000.0, now=now)
            assert risk_governor.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=now)["tripped"] is False
            gas.return_value = _snap(10000.0, now=now)  # healthy reading in between
            assert risk_governor.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=now)["tripped"] is False
            gas.return_value = _snap(8000.0, now=now)  # single breach again -> still not confirmed
            assert risk_governor.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=now)["tripped"] is False
        db_session.refresh(st)
        assert st.execution_mode == "AUTO"
    finally:
        st.execution_mode = "AUTO"
        db_session.commit()
        _cleanup_halt_events(db_session)


def test_equity_reliability_rejects_login_mismatch(db_session):
    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    created = False
    if prof is None:
        prof = MT5AccountProfile(account_type="DEMO")
        db_session.add(prof)
        created = True
    orig_login = prof.login_id
    try:
        prof.login_id = 111111
        db_session.commit()
        ok, reason = risk_governor.assess_equity_reliability(db_session, _snap(5000.0, login=222222))
        assert ok is False and reason.startswith("LOGIN_MISMATCH")
        ok2, _ = risk_governor.assess_equity_reliability(db_session, _snap(5000.0, login=111111))
        assert ok2 is True
        ok3, reason3 = risk_governor.assess_equity_reliability(db_session, _snap(5000.0, source="DB_PROFILE"))
        assert ok3 is False and reason3 == "SOURCE_DB_PROFILE"
    finally:
        if created:
            db_session.delete(prof)
        else:
            prof.login_id = orig_login
        db_session.commit()


def test_circuit_breaker_holds_on_glitched_equity_and_persists_trips(db_session):
    # Fixed mid-broker-day clock far from other tests' ledger rows (avoids midnight rollover / leftovers)
    now = datetime(2027, 1, 5, 10, 0, tzinfo=timezone.utc)
    clock = patch("backend.app.ai_brain.scheduler.now_utc", return_value=now)
    clock.start()
    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_daily = st.daily_dd_limit_pct
    db_session.query(RiskGovernorState).delete(synchronize_session=False)
    db_session.commit()
    _cleanup_halt_events(db_session)
    try:
        st.daily_dd_limit_pct = Decimal("2.50")
        st.weekly_dd_limit_pct = Decimal("50.00")
        st.monthly_dd_limit_pct = Decimal("50.00")
        db_session.commit()
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=now)

        # Equity-only drop (no realized ledger loss) seen through a stale DB snapshot -> hold, no latch.
        glitch = _snap(9000.0, source="DB_PROFILE", now=now)
        with patch.object(mt5_connector, "is_connected", False), patch(
            "backend.app.ai_brain.scheduler.account_state_service.get_account_state", return_value=glitch
        ), patch("backend.app.core.risk_governor.account_state_service.get_account_state", return_value=glitch):
            ok, msg = sched._check_daily_drawdown_circuit_breaker(db_session)
        assert ok is False
        assert msg.startswith("CIRCUIT_BREAKER_HOLD")
        assert sched.circuit_breaker_tripped is False

        # Realized ledger loss is hard evidence: latches immediately and is persisted with its reason.
        db_session.add(
            TradeLedger(
                account_type="DEMO", position_id=919901, order_ticket=919901, symbol="GOLD#", magic_number=1001,
                mode="SCALP", direction="BUY", status="CLOSED", lots=Decimal("0.10"), initial_lots=Decimal("0.10"),
                entry_price=Decimal("2650.00"), sl=Decimal("2640.00"), tp1=Decimal("2670.00"), tp2=Decimal("2680.00"),
                exit_price=Decimal("2640.00"), gross_pnl=Decimal("-400.00"), net_pnl=Decimal("-400.00"),
                exit_reason="SL_HIT", opened_at_utc=now - timedelta(minutes=10), closed_at_utc=now - timedelta(minutes=1),
            )
        )
        db_session.commit()
        live = _snap(9600.0, now=now)
        with patch.object(mt5_connector, "is_connected", False), patch(
            "backend.app.ai_brain.scheduler.account_state_service.get_account_state", return_value=live
        ), patch("backend.app.core.risk_governor.account_state_service.get_account_state", return_value=live), patch(
            "backend.app.db.epoch_utils.get_pnl_reset_timestamp", return_value=now - timedelta(hours=1)
        ):
            ok2, msg2 = sched._check_daily_drawdown_circuit_breaker(db_session)
        assert ok2 is False and "CIRCUIT_BREAKER_TRIPPED" in msg2
        assert sched.circuit_breaker_tripped is True

        ev = (
            db_session.query(SystemHealthEvent)
            .filter(SystemHealthEvent.component == "CIRCUIT_BREAKER")
            .order_by(SystemHealthEvent.id.desc())
            .first()
        )
        assert ev is not None and "Circuit Breaker Tripped" in ev.title
        assert json.loads(ev.details_json)["reason"]
        last = sched.get_last_circuit_breaker_event(db_session)
        assert last and last["component"] == "CIRCUIT_BREAKER" and last["reason"]
    finally:
        clock.stop()
        sched.circuit_breaker_tripped = False
        sched.circuit_breaker_until_utc = None
        db_session.query(TradeLedger).filter(TradeLedger.position_id == 919901).delete(synchronize_session=False)
        st.daily_dd_limit_pct = orig_daily
        db_session.commit()
        _cleanup_halt_events(db_session)


def test_extract_wait_gate_returns_first_failed_gate():
    audit = {
        "gate_1_regime_session": "PASS - London session",
        "gate_2_mtf_structure": "FAIL - price at 4% of dealing range",
        "gate_3_candle_orderflow": "FAIL - chop",
        "gate_4_friction_correlation": "PASS",
        "gate_5_rr_geometry": "PASS",
    }
    gate, reason = extract_wait_gate(audit)
    assert gate == "GATE_2_MTF_STRUCTURE"
    assert "dealing range" in reason
    assert extract_wait_gate({k: "PASS" for k in audit}) == ("ALL_PASS", None)
    assert extract_wait_gate(None) == ("NO_AUDIT", None)
    assert extract_wait_gate({}) == ("NO_AUDIT", None)


def test_drop_forming_bar_only_drops_unclosed_candle():
    now = datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc)
    times = pd.date_range(end=datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc), periods=5, freq="h")
    df = pd.DataFrame({"time": times, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
    # Last H1 bar opened 10:00 and closes 11:00 -> still forming at 10:30
    assert len(drop_forming_bar(df, "H1", now)) == 4
    # At 11:00 the same bar is closed
    assert len(drop_forming_bar(df, "H1", datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc))) == 5
    # Unknown TF is left untouched
    assert len(drop_forming_bar(df, "X9", now)) == 5


def test_ea_heartbeat_read_from_chartbot_files(db_session, tmp_path):
    wd = WatchdogService(spool_file=tmp_path / "spool.jsonl")
    fresh = tmp_path / "chartbot_GOLD_hash.json"
    fresh.write_text(json.dumps({"symbol": "GOLD#", "account_login": 1, "timestamp": 0}), encoding="utf-8")
    stale = tmp_path / "chartbot_EURUSD_hash.json"
    stale.write_text(json.dumps({"symbol": "EURUSD#", "account_login": 1, "timestamp": 0}), encoding="utf-8")
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()
    os.utime(stale, (old_ts, old_ts))
    # This XM account charts plain broker symbols, so chartbot_SILVER.json protects SILVER#.
    (tmp_path / "chartbot_SILVER.json").write_text(json.dumps({"symbol": "SILVER"}), encoding="utf-8")

    hb = wd.read_ea_heartbeats(tmp_path)
    assert "GOLD#" in hb and "GOLD" in hb
    assert "SILVER#" in hb and "SILVER" in hb
    assert wd.ea_heartbeat_ok("GOLD#", timeout_sec=120) is True
    assert wd.ea_heartbeat_ok("EURUSD#", timeout_sec=120) is False
    assert wd.ea_heartbeat_ok("SILVER#", timeout_sec=120) is True
    assert wd.ea_heartbeat_ok("SILVER", timeout_sec=120) is True

    pair = db_session.query(TradingPairBot).filter_by(symbol="GOLD#").first()
    if pair is None:
        return
    orig = pair.ea_last_heartbeat_utc
    try:
        pair.ea_last_heartbeat_utc = None
        db_session.commit()
        assert wd.sync_ea_heartbeats_to_db(db_session) >= 1
        db_session.refresh(pair)
        assert pair.ea_last_heartbeat_utc is not None
    finally:
        pair.ea_last_heartbeat_utc = orig
        db_session.commit()
