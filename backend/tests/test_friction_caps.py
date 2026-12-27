"""Per-pair spread-friction caps are one source of truth for the deterministic gate and the Gemini prompt."""

import numpy as np
import pandas as pd

from backend.app.ai_brain.gemini_supervisor import build_supervisor_prompt
from backend.app.ai_brain.swing_structure_engine import compute_short_horizon_targets
from backend.app.core.friction_caps import (
    LEGACY_SPREAD_CAP_PCT,
    all_caps,
    get_effective_spread_cap_pct_of_sl,
    get_max_spread_pct_of_sl,
)
from backend.app.core.risk_engine import risk_engine


def test_caps_resolve_per_pair_mode_and_alias():
    assert get_max_spread_pct_of_sl("EURUSD#", "SWING") == 15.0
    assert get_max_spread_pct_of_sl("EURUSD", "SCALP") == 15.0
    assert get_max_spread_pct_of_sl("GOLD#", "SWING") == 12.0
    assert get_max_spread_pct_of_sl(None, "SWING") == LEGACY_SPREAD_CAP_PCT["SWING"]
    assert get_max_spread_pct_of_sl("UNKNOWN#", "SCALP") == LEGACY_SPREAD_CAP_PCT["SCALP"]


def test_no_pair_pays_more_than_15_percent_of_its_stop():
    for sym, caps in all_caps().items():
        for mode, cap in caps.items():
            assert cap <= 15.0 and get_effective_spread_cap_pct_of_sl(sym, mode) <= 15.0, (sym, mode)


def test_gate_uses_per_pair_cap():
    # EURUSD SWING: 1.7-pip spread on a 12-pip stop = 14.2% -> passes the 15% cap (failed the old 6% cap)
    kwargs = dict(
        direction="SELL", entry=1.07400, sl=1.07520, tp1=1.07200, tp2=1.07100, mode="SWING",
        current_spread_price=0.00017, ltf_atr_14=0.00060,
    )
    ok, msg = risk_engine.validate_trade_geometry_and_rr(symbol="EURUSD#", **kwargs)
    assert ok is True, msg
    ok_legacy, msg_legacy = risk_engine.validate_trade_geometry_and_rr(**kwargs)
    assert ok_legacy is False and "Spread friction" in msg_legacy

    # Spread blowout above the pair cap is still blocked
    kwargs["current_spread_price"] = 0.00019  # 15.8% of SL
    ok_wide, msg_wide = risk_engine.validate_trade_geometry_and_rr(symbol="EURUSD#", **kwargs)
    assert ok_wide is False and "15.0%" in msg_wide


def test_prompt_states_the_same_cap_as_the_gate():
    prompt = build_supervisor_prompt({"symbol": "BTCUSD#", "trade_style": "SWING", "spread_pct_of_sl": 9.0})
    cap = get_max_spread_pct_of_sl("BTCUSD#", "SWING")
    assert f"spread_pct_of_sl > {cap}%" in prompt
    assert "> 6%" not in prompt


def _bars(prices, freq):
    t = pd.date_range("2026-12-01", periods=len(prices), freq=freq)
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame({"time": t, "open": p, "high": p + 0.5, "low": p - 0.5, "close": p, "tick_volume": 100})


def test_tp1_skips_micro_swing_that_cannot_pay_min_rr():
    # Zig-zag M15 history above entry: a tiny swing high just above entry, bigger swing highs further up.
    base = [100 + 3 * np.sin(i / 3.0) + (i % 7 == 0) * 4 for i in range(120)]
    m15 = _bars(base, "15min")
    entry = float(m15["close"].iloc[-2]) - 0.2
    nearest = compute_short_horizon_targets(
        symbol="GOLD#", direction="BUY", entry=entry, mode="SCALP", df_m15=m15, tp1_selection="NEAREST"
    )
    first_valid = compute_short_horizon_targets(
        symbol="GOLD#", direction="BUY", entry=entry, mode="SCALP", df_m15=m15, tp1_selection="FIRST_VALID"
    )
    assert first_valid["tp1_rr"] >= nearest["tp1_rr"]
    if not nearest["valid_target"] and first_valid["valid_target"]:
        assert first_valid["tp1_skipped_levels"]
