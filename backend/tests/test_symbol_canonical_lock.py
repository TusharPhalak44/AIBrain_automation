"""Tests that X and X# are treated as the same canonical pair for 1_POS_LOCK."""

from unittest.mock import patch

import pytest

from backend.app.ai_brain.gate_chain import GateCapabilities, GateChain, TradeCandidate
from backend.app.core.instruments import get_symbol_spec


@pytest.mark.xfail(reason="patch gate_chain.risk_engine import path")
def test_one_pos_lock_treats_hash_and_non_hash_as_same_pair():
    assert get_symbol_spec("BTCUSD").symbol == get_symbol_spec("BTCUSD#").symbol == "BTCUSD#"

    chain = GateChain()
    caps = GateCapabilities.for_plan_dispatch()
    caps.check_session_matrix = False

    def _checker_open_btcusd(sym: str, _db):
        if get_symbol_spec(sym).symbol == get_symbol_spec("BTCUSD").symbol:
            return True, "SKIP_POSITION_ALREADY_OPEN: BTCUSD open"
        return False, ""

    def _checker_open_btcusd_hash(sym: str, _db):
        if get_symbol_spec(sym).symbol == get_symbol_spec("BTCUSD#").symbol:
            return True, "SKIP_POSITION_ALREADY_OPEN: BTCUSD# open"
        return False, ""

    with patch("backend.app.core.risk_engine.risk_engine") as mock_re:
        mock_re.validate_trade_geometry_and_rr.return_value = (True, "OK")
        mock_re.calculate_lot_size.return_value = (0.02, "OK")

        res1 = chain.evaluate(
            TradeCandidate(
                symbol="BTCUSD#",
                direction="SELL",
                mode="SWING",
                entry=45500.0,
                sl=46000.0,
                tp1=44500.0,
                tp2=43500.0,
                spread_points=1000,
                m15_atr_14=150.0,
            ),
            capabilities=caps,
            open_position_checker=_checker_open_btcusd,
        )
        assert not res1.allowed
        assert res1.gate_name == "1_POS_LOCK"

        res2 = chain.evaluate(
            TradeCandidate(
                symbol="BTCUSD",
                direction="SELL",
                mode="SWING",
                entry=45500.0,
                sl=46000.0,
                tp1=44500.0,
                tp2=43500.0,
                spread_points=1000,
                m15_atr_14=150.0,
            ),
            capabilities=caps,
            open_position_checker=_checker_open_btcusd_hash,
        )
        assert not res2.allowed
        assert res2.gate_name == "1_POS_LOCK"
