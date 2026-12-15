"""LLM mode synonyms (DAY_TRADE / INTRADAY / BREAKOUT) map onto SCALP / SWING instead of DSL_SCHEMA_ERROR."""

import pytest

from backend.app.strategy_factory.setup_dsl import normalize_dsl_setup


def _dsl(mode, tf="M15"):
    return {
        "name": "Mode synonym test",
        "symbol": "GOLD#",
        "signal_tf": tf,
        "htf_filter": "H4",
        "session_window": "ALL",
        "entry_type": "MARKET",
        "mode": mode,
        "entry_trigger": {"kind": "PRICE_BREAKOUT", "lookback": 20, "close_confirm": True},
        "filters": [],
    }


@pytest.mark.parametrize(
    "mode,tf,expected",
    [
        ("DAY_TRADE", "M15", "SCALP"),
        ("INTRADAY", "M30", "SCALP"),
        ("BREAKOUT", "H1", "SWING"),
        ("swing", "M15", "SWING"),
        ("Scalping", "H4", "SCALP"),
        ("POSITION", "M15", "SWING"),
    ],
)
def test_mode_synonyms_normalize(mode, tf, expected):
    res = normalize_dsl_setup(_dsl(mode, tf))
    assert res.ok, res.error
    assert res.spec.mode == expected
    if mode != expected:
        assert any(w.startswith("MODE_NORMALIZED") for w in res.warnings)
