"""Tests that X and X# are treated as the same canonical pair for 1_POS_LOCK."""

from backend.app.ai_brain.gate_chain import GateCapabilities, GateChain, TradeCandidate
from backend.app.core.instruments import get_symbol_spec


def test_one_pos_lock_treats_hash_and_non_hash_as_same_pair(db_session):
    assert get_symbol_spec("BTCUSD").symbol == get_symbol_spec("BTCUSD#").symbol == "BTCUSD#"

    caps = GateCapabilities.for_plan_dispatch()
    caps.check_session_matrix = caps.check_news_blackout = False

    # Contract: the checker returns (ok, message); ok=False means a position is already open.
    def _checker_for(open_symbol: str):
        def _check(sym: str, _db):
            if get_symbol_spec(sym).symbol == get_symbol_spec(open_symbol).symbol:
                return False, f"SKIP_POSITION_ALREADY_OPEN: {open_symbol} open"
            return True, "OK"

        return _check

    for candidate_symbol, open_symbol in (("BTCUSD#", "BTCUSD"), ("BTCUSD", "BTCUSD#")):
        res = GateChain().evaluate(
            TradeCandidate(
                symbol=candidate_symbol,
                direction="SELL",
                mode="SWING",
                entry=45500.0,
                sl=46000.0,
                tp1=44500.0,
                tp2=43500.0,
                spread_points=1000,
                m15_atr_14=150.0,
            ),
            db=db_session,
            capabilities=caps,
            open_position_checker=_checker_for(open_symbol),
        )
        assert not res.allowed
        assert res.gate_name == "1_POS_LOCK"


def test_live_lock_checker_matches_ledger_rows_with_and_without_suffix(db_session):
    from datetime import datetime, timezone
    from decimal import Decimal

    from backend.app.ai_brain.scheduler import scheduler
    from backend.app.db.models import AppSettings, TradeLedger

    st = db_session.query(AppSettings).filter_by(id=1).first()
    account = (st.active_account_type if st else None) or "DEMO"
    for open_symbol, scan_symbol in (("BTCUSD", "BTCUSD#"), ("BTCUSD#", "BTCUSD")):
        row = TradeLedger(
            account_type=account, position_id=987650002, symbol=open_symbol, magic_number=2001, mode="SWING", direction="BUY", status="OPEN",
            lots=Decimal("0.01"), initial_lots=Decimal("0.01"), entry_price=Decimal("90000"), sl=Decimal("89000"),
            tp1=Decimal("91500"), tp2=Decimal("92500"), opened_at_utc=datetime.now(timezone.utc),
        )
        db_session.add(row)
        db_session.commit()
        try:
            ok, _ = scheduler._check_symbol_open_position_lock(scan_symbol, db_session)
            assert ok is False
        finally:
            db_session.delete(row)
            db_session.commit()
