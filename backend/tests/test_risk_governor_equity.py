"""Tests for risk_governor MT5 equity hydration and DB_PROFILE fallback."""

from types import SimpleNamespace
from unittest.mock import patch

from backend.app.core.account_state import account_state_service


def test_account_state_prefers_live_mt5_over_db_profile():
    live_info = SimpleNamespace(equity=1750.50, balance=1740.00, margin=0.0, margin_free=1750.50, profit=10.50)
    with patch("backend.app.core.account_state.mt5_connector") as mock_conn, patch(
        "backend.app.mt5_bridge.mt5_actor.mt5_actor"
    ) as mock_actor:
        mock_conn.is_connected = True
        mock_actor.execute_sync.return_value = live_info
        snap = account_state_service.get_account_state(db=None, account_type="DEMO")
        assert snap.equity == 1750.50
        assert "MT5" in snap.source.upper()
        assert "DB_PROFILE" not in snap.source.upper()
