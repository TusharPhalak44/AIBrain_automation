"""Single source of truth for spread-friction caps and SWING stop sizing.

Every place that judges "spread as a % of the stop-loss distance" reads its cap from here:
  * the deterministic gate (`risk_engine.validate_trade_geometry_and_rr`, used by `gate_chain`
    for live scans, M1 plan dispatch and PIPELINE_REPLAY),
  * `execution.trade_rules` (parameterised strategy plans),
  * the Gemini supervisor prompt (Gate 4 text is formatted with these numbers).

Calibration (Dec 2026): active-hour (06-20 UTC) median spreads of the live XM `#` account
(`spread_cost_profiles`) were replayed over ~3,000 M15 bars of real MT5 history per symbol through
`compute_short_horizon_targets` (SCALP and SWING, BUY and SELL). The cap per pair sits a little above
the median spread-%-of-SL of setups that also clear the R:R floor, so a normal-spread setup passes and a
widened spread (news, rollover, thin liquidity) is blocked. No cap is tighter than the old 15% SCALP / 6% SWING,
and none exceeds 25%: above that the spread
costs more than a quarter of 1R on every trade.

Measured median spread % of SL on R:R-valid setups (SCALP / SWING):
  GOLD 2.2 / 1.6, OILCash 5.9 / 4.5, SILVER 9.5 / 7.3, BTCUSD 14.0 / 10.4, USDJPY 15.8 / 11.7,
  GBPJPY 15.0 / 11.7, EURUSD 18.1 / 14.6, GBPUSD 18.4 / 14.3, USDCAD 25.8 / 20.1, AUDUSD 24.0 / 20.4,
  ETHUSD 27.9 / 25.2, SOLUSD ~84 / ~92, XRPUSD ~72 / ~72.
SOLUSD# and XRPUSD# spreads on this account are far above any sane cap, so they stay effectively blocked.

28 Dec 2026: `MAX_SPREAD_PCT_OF_SL` limits every pair to 15%, with no tolerance on top. In a 400-day replay of all
14 pairs, entries above 15% lost in both halves (docs/PAIR_REPLAY_2026-12-28.md). Lower per-pair caps still apply.
"""

from typing import Dict, Optional, Tuple

# SWING stops must be at least this multiple of H1 ATR(14) (in addition to the 1.2 x M15 ATR noise floor).
# Dec 2026 replay (7 pairs, Jun-Dec, net of spread): moving SWING stops from 1.0x H1 ATR to beyond the H1 swing with a
# 1.5x floor cut the average loss per trade in both the discovery and the hold-out half. Lot size shrinks to match.
SWING_H1_ATR_SL_FLOOR_MULT = 1.5
SWING_H1_ATR_SL_MAX_MULT = 3.0
SWING_TP1_FALLBACK_R = 1.5
SWING_TP1_MAX_R = 2.0
SWING_TP2_FALLBACK_R = 2.5

# Legacy caps, still used for any symbol that has no calibrated entry.
LEGACY_SPREAD_CAP_PCT: Dict[str, float] = {"SCALP": 15.0, "SWING": 6.0}

# No pair or mode may pay more than this share of its stop in spread (approved by the owner on 28 Dec 2026).
MAX_SPREAD_PCT_OF_SL = 15.0

# (SCALP cap %, SWING cap %) of SL distance, keyed by canonical symbol.
SPREAD_CAP_PCT_OF_SL: Dict[str, Tuple[float, float]] = {
    "GOLD#": (15.0, 12.0),
    "SILVER#": (15.0, 12.0),
    "OILCash#": (15.0, 8.0),
    "BRENTCash#": (15.0, 8.0),
    "BTCUSD#": (18.0, 15.0),
    "ETHUSD#": (25.0, 22.0),
    "SOLUSD#": (25.0, 22.0),
    "XRPUSD#": (25.0, 22.0),
    "EURUSD#": (22.0, 18.0),
    "GBPUSD#": (22.0, 18.0),
    "USDJPY#": (20.0, 15.0),
    "GBPJPY#": (20.0, 15.0),
    "AUDUSD#": (25.0, 22.0),
    "USDCAD#": (25.0, 22.0),
}


def _canonical(symbol: Optional[str]) -> Optional[str]:
    if not symbol:
        return None
    s = str(symbol).strip()
    su = s.upper()
    try:
        # Exact key or declared alias only (get_symbol_spec falls back to a default spec for unknown symbols).
        from backend.app.core.instruments import INSTRUMENT_UNIVERSE

        for key, spec in INSTRUMENT_UNIVERSE.items():
            if su == key.upper() or su in {a.upper() for a in (spec.aliases or [])}:
                return key
    except Exception:
        pass
    return s if s.endswith("#") else f"{s}#"


def get_max_spread_pct_of_sl(symbol: Optional[str], mode: str) -> float:
    """Maximum allowed spread as a percentage (0-100) of the SL distance for this symbol and mode."""
    mode_u = "SCALP" if str(mode or "").upper() == "SCALP" else "SWING"
    key = _canonical(symbol)
    caps = SPREAD_CAP_PCT_OF_SL.get(key) if key else None
    if caps is None:
        return LEGACY_SPREAD_CAP_PCT[mode_u]
    return min(float(caps[0] if mode_u == "SCALP" else caps[1]), MAX_SPREAD_PCT_OF_SL)


def get_effective_spread_cap_pct_of_sl(symbol: Optional[str], mode: str, tolerance: float = 0.10) -> float:
    """Effective spread cap % of SL with +10% tolerance (e.g. 12.2% vs 12.0% passes), never above the 15% limit."""
    return min(round(get_max_spread_pct_of_sl(symbol, mode) * (1.0 + float(tolerance)), 4), MAX_SPREAD_PCT_OF_SL)


def all_caps() -> Dict[str, Dict[str, float]]:
    """Caps table for API/UI display."""
    return {sym: {m: get_max_spread_pct_of_sl(sym, m) for m in ("SCALP", "SWING")} for sym in SPREAD_CAP_PCT_OF_SL}
