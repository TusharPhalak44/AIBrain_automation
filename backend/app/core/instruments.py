"""Centralized Single Source of Truth (SSOT) 14-Pair Instrument Registry & Auto-Resolver.

Supports the exact 14 high-liquidity XM Ultra Low / Cash CFD instruments:
- FOREX (6): EURUSD# (5 digits), USDJPY# (3 digits), GBPUSD# (5 digits), USDCAD# (5 digits), AUDUSD# (5 digits), GBPJPY# (3 digits)
- COMMODITIES (4): GOLD# (2 digits), SILVER# (3 digits), OILCash# (2 digits), BRENTCash# (2 digits)
- CRYPTO 24/7 (4): BTCUSD# (2 digits), ETHUSD# (2 digits), SOLUSD# (2 digits), XRPUSD# (5 digits)
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class InstrumentSpec:
    symbol: str
    asset_class: str  # FOREX, COMMODITIES, CRYPTO
    display_name: str
    base_currency: str
    quote_currency: str
    contract_size: float
    digits: int
    tick_size: float
    tick_value: float
    volume_min: float
    volume_step: float
    volume_max: float
    swap_long: float
    swap_short: float
    three_day_swap_day: int  # 2 = Wednesday
    default_spread_points: int
    max_spread_points: int
    default_slippage_points: int
    is_24_7: bool
    active_sessions: List[str] = field(default_factory=lambda: ["ALL"])
    aliases: List[str] = field(default_factory=list)
    scalp_strategy_id: Optional[int] = 1
    swing_strategy_id: Optional[int] = 3
    max_tp_price_distance: float = 0.0
    max_tp_usd_per_lot: float = 0.0
    atr_fallback: float = 0.0015
    default_deviation: int = 20


# 14 High-Liquidity XM Ultra Low & Cash CFD Instruments
INSTRUMENT_UNIVERSE: Dict[str, InstrumentSpec] = {
    # =========================================================================
    # FOREX (6)
    # =========================================================================
    "EURUSD#": InstrumentSpec(
        symbol="EURUSD#",
        asset_class="FOREX",
        display_name="EUR/USD",
        base_currency="EUR",
        quote_currency="USD",
        contract_size=100000.0,
        digits=5,
        tick_size=0.00001,
        tick_value=1.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=-6.80,
        swap_short=2.10,
        three_day_swap_day=2,
        default_spread_points=12,
        max_spread_points=35,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["LONDON_OPEN", "NY_OVERLAP"],
        aliases=["EURUSD", "EURUSD.raw", "EURUSDm", "EURUSD#"],
        scalp_strategy_id=2,  # Session Breakout
        swing_strategy_id=3,  # Trend Pullback
        max_tp_price_distance=0.0150,
        max_tp_usd_per_lot=1500.0,
    ),
    "USDJPY#": InstrumentSpec(
        symbol="USDJPY#",
        asset_class="FOREX",
        display_name="USD/JPY",
        base_currency="USD",
        quote_currency="JPY",
        contract_size=100000.0,
        digits=3,
        tick_size=0.001,
        tick_value=0.67,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=10.50,
        swap_short=-18.00,
        three_day_swap_day=2,
        default_spread_points=14,
        max_spread_points=40,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["ASIAN_RANGE", "NY_OVERLAP"],
        aliases=["USDJPY", "USDJPY.raw", "USDJPYm", "USDJPY#"],
        scalp_strategy_id=2,
        swing_strategy_id=3,
        max_tp_price_distance=2.00,
        max_tp_usd_per_lot=1340.0,
        atr_fallback=0.20,
    ),
    "GBPUSD#": InstrumentSpec(
        symbol="GBPUSD#",
        asset_class="FOREX",
        display_name="GBP/USD",
        base_currency="GBP",
        quote_currency="USD",
        contract_size=100000.0,
        digits=5,
        tick_size=0.00001,
        tick_value=1.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=-4.50,
        swap_short=-1.20,
        three_day_swap_day=2,
        default_spread_points=15,
        max_spread_points=40,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["LONDON_OPEN", "NY_OVERLAP"],
        aliases=["GBPUSD", "GBPUSD.raw", "GBPUSDm", "GBPUSD#"],
        scalp_strategy_id=1,  # Liquidity Sweep + FVG
        swing_strategy_id=3,
        max_tp_price_distance=0.0160,
        max_tp_usd_per_lot=1600.0,
    ),
    "USDCAD#": InstrumentSpec(
        symbol="USDCAD#",
        asset_class="FOREX",
        display_name="USD/CAD",
        base_currency="USD",
        quote_currency="CAD",
        contract_size=100000.0,
        digits=5,
        tick_size=0.00001,
        tick_value=0.74,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=3.20,
        swap_short=-7.90,
        three_day_swap_day=2,
        default_spread_points=16,
        max_spread_points=45,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["NY_OVERLAP"],
        aliases=["USDCAD", "USDCAD.raw", "USDCADm", "USDCAD#"],
        scalp_strategy_id=2,
        swing_strategy_id=3,
        max_tp_price_distance=0.0150,
        max_tp_usd_per_lot=1110.0,
    ),
    "AUDUSD#": InstrumentSpec(
        symbol="AUDUSD#",
        asset_class="FOREX",
        display_name="AUD/USD",
        base_currency="AUD",
        quote_currency="USD",
        contract_size=100000.0,
        digits=5,
        tick_size=0.00001,
        tick_value=1.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=-3.10,
        swap_short=0.80,
        three_day_swap_day=2,
        default_spread_points=14,
        max_spread_points=40,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["ASIAN_RANGE", "LONDON_OPEN"],
        aliases=["AUDUSD", "AUDUSD.raw", "AUDUSDm", "AUDUSD#"],
        scalp_strategy_id=1,
        swing_strategy_id=3,
        max_tp_price_distance=0.0140,
        max_tp_usd_per_lot=1400.0,
    ),
    "GBPJPY#": InstrumentSpec(
        symbol="GBPJPY#",
        asset_class="FOREX",
        display_name="GBP/JPY",
        base_currency="GBP",
        quote_currency="JPY",
        contract_size=100000.0,
        digits=3,
        tick_size=0.001,
        tick_value=0.67,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=14.80,
        swap_short=-22.40,
        three_day_swap_day=2,
        default_spread_points=22,
        max_spread_points=60,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["LONDON_OPEN", "NY_OVERLAP"],
        aliases=["GBPJPY", "GBPJPY.raw", "GBPJPYm", "GBPJPY#"],
        scalp_strategy_id=1,
        swing_strategy_id=3,
        max_tp_price_distance=2.20,
        max_tp_usd_per_lot=1474.0,
        atr_fallback=0.25,
    ),

    # =========================================================================
    # COMMODITIES (4)
    # =========================================================================
    "GOLD#": InstrumentSpec(
        symbol="GOLD#",
        asset_class="COMMODITIES",
        display_name="Gold (Spot XAU/USD)",
        base_currency="XAU",
        quote_currency="USD",
        contract_size=100.0,
        digits=2,
        tick_size=0.01,
        tick_value=1.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=-27.50,
        swap_short=14.20,
        three_day_swap_day=2,
        default_spread_points=25,
        max_spread_points=90,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["LONDON_OPEN", "NY_OVERLAP"],
        aliases=["GOLD", "GOLD#", "XAUUSD", "XAUUSD#", "GOLDm"],
        scalp_strategy_id=1,
        swing_strategy_id=3,
        max_tp_price_distance=45.0,
        max_tp_usd_per_lot=4500.0,
        atr_fallback=3.0,
    ),
    "SILVER#": InstrumentSpec(
        symbol="SILVER#",
        asset_class="COMMODITIES",
        display_name="Silver (Spot XAG/USD)",
        base_currency="XAG",
        quote_currency="USD",
        contract_size=5000.0,
        digits=3,
        tick_size=0.001,
        tick_value=5.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=50.0,
        swap_long=-12.40,
        swap_short=4.50,
        three_day_swap_day=2,
        default_spread_points=28,
        max_spread_points=100,
        default_slippage_points=2,
        is_24_7=False,
        active_sessions=["LONDON_OPEN", "NY_OVERLAP"],
        aliases=["SILVER", "SILVER#", "XAGUSD", "XAGUSD#", "SILVERm"],
        scalp_strategy_id=1,
        swing_strategy_id=3,
        max_tp_price_distance=1.20,
        max_tp_usd_per_lot=6000.0,
        atr_fallback=0.25,
    ),
    "OILCash#": InstrumentSpec(
        symbol="OILCash#",
        asset_class="COMMODITIES",
        display_name="WTI Crude Oil Cash",
        base_currency="OIL",
        quote_currency="USD",
        contract_size=100.0,
        digits=2,
        tick_size=0.01,
        tick_value=1.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=-8.50,
        swap_short=2.10,
        three_day_swap_day=2,
        default_spread_points=35,
        max_spread_points=60,
        default_slippage_points=3,
        is_24_7=False,
        active_sessions=["LONDON_OPEN", "NY_OVERLAP"],
        aliases=["OILCash", "OILCash#", "USOIL#", "USOIL", "OIL#", "OIL", "USOILCash"],
        scalp_strategy_id=1,
        swing_strategy_id=3,
        max_tp_price_distance=3.00,
        max_tp_usd_per_lot=300.0,
        atr_fallback=0.85,
    ),
    "BRENTCash#": InstrumentSpec(
        symbol="BRENTCash#",
        asset_class="COMMODITIES",
        display_name="Brent Crude Oil Cash",
        base_currency="BRENT",
        quote_currency="USD",
        contract_size=100.0,
        digits=2,
        tick_size=0.01,
        tick_value=1.0,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=100.0,
        swap_long=-8.90,
        swap_short=1.80,
        three_day_swap_day=2,
        default_spread_points=35,
        max_spread_points=60,
        default_slippage_points=3,
        is_24_7=False,
        active_sessions=["LONDON_OPEN", "NY_OVERLAP"],
        aliases=["BRENTCash", "BRENTCash#", "UKOIL#", "UKOIL", "BRENT#", "BRENT", "UKOILCash"],
        scalp_strategy_id=1,
        swing_strategy_id=3,
        max_tp_price_distance=3.00,
        max_tp_usd_per_lot=300.0,
        atr_fallback=0.85,
    ),

    # =========================================================================
    # CRYPTO 24/7 (4)
    # =========================================================================
    "BTCUSD#": InstrumentSpec(
        symbol="BTCUSD#",
        asset_class="CRYPTO",
        display_name="Bitcoin (USD CFD)",
        base_currency="BTC",
        quote_currency="USD",
        contract_size=1.0,
        digits=2,
        tick_size=0.01,
        tick_value=0.01,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=10.0,
        swap_long=-15.00,
        swap_short=-15.00,
        three_day_swap_day=2,
        default_spread_points=2500,
        max_spread_points=6000,
        default_slippage_points=15,
        is_24_7=True,
        active_sessions=["24/7"],
        aliases=["BTCUSD", "BTCUSD#", "BTC#", "BTCUSDm"],
        scalp_strategy_id=4,  # 24/7 Crypto Squeeze
        swing_strategy_id=3,
        max_tp_price_distance=3000.0,
        max_tp_usd_per_lot=3000.0,
        atr_fallback=300.0,
    ),
    "ETHUSD#": InstrumentSpec(
        symbol="ETHUSD#",
        asset_class="CRYPTO",
        display_name="Ethereum (USD CFD)",
        base_currency="ETH",
        quote_currency="USD",
        contract_size=1.0,
        digits=2,
        tick_size=0.01,
        tick_value=0.01,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=50.0,
        swap_long=-12.00,
        swap_short=-12.00,
        three_day_swap_day=2,
        default_spread_points=350,
        max_spread_points=800,
        default_slippage_points=15,
        is_24_7=True,
        active_sessions=["24/7"],
        aliases=["ETHUSD", "ETHUSD#", "ETH#", "ETHUSDm"],
        scalp_strategy_id=4,
        swing_strategy_id=3,
        max_tp_price_distance=180.0,
        max_tp_usd_per_lot=180.0,
        atr_fallback=30.0,
    ),
    "SOLUSD#": InstrumentSpec(
        symbol="SOLUSD#",
        asset_class="CRYPTO",
        display_name="Solana (USD CFD)",
        base_currency="SOL",
        quote_currency="USD",
        contract_size=1.0,
        digits=2,
        tick_size=0.01,
        tick_value=0.01,
        volume_min=0.01,
        volume_step=0.01,
        volume_max=200.0,
        swap_long=-10.00,
        swap_short=-10.00,
        three_day_swap_day=2,
        default_spread_points=60,
        max_spread_points=200,
        default_slippage_points=15,
        is_24_7=True,
        active_sessions=["24/7"],
        aliases=["SOLUSD", "SOLUSD#", "SOL#", "SOLUSDm"],
        scalp_strategy_id=4,
        swing_strategy_id=3,
        max_tp_price_distance=12.0,
        max_tp_usd_per_lot=12.0,
        atr_fallback=2.0,
    ),
    "XRPUSD#": InstrumentSpec(
        symbol="XRPUSD#",
        asset_class="CRYPTO",
        display_name="Ripple (USD CFD)",
        base_currency="XRP",
        quote_currency="USD",
        contract_size=1000.0,
        digits=5,  # live XM XRPUSD quotes 5 digits (point 0.00001); spread profiles are in these points
        tick_size=0.00001,
        tick_value=0.01,  # same USD per 1.0 price move per lot as before (1000 * 1.0)
        volume_min=0.01,
        volume_step=0.01,
        volume_max=500.0,
        swap_long=-8.00,
        swap_short=-8.00,
        three_day_swap_day=2,
        default_spread_points=800,
        max_spread_points=1000,
        default_slippage_points=10,
        is_24_7=True,
        active_sessions=["24/7"],
        aliases=["XRPUSD", "XRPUSD#", "XRP#", "XRPUSDm"],
        scalp_strategy_id=4,
        swing_strategy_id=3,
        max_tp_price_distance=0.15,
        max_tp_usd_per_lot=150.0,
        atr_fallback=0.02,
    ),
}

ALL_SYMBOLS: List[str] = list(INSTRUMENT_UNIVERSE.keys())

# Cache of MT5 resolved symbol names e.g. "OILCash#" -> "OILCash" or "USOIL#"
_RESOLVED_MT5_SYMBOLS: Dict[str, str] = {}


def resolve_mt5_symbol(target_symbol: str) -> str:
    """
    Query MetaTrader 5 terminal to verify symbol exists in MarketWatch.
    Falls back gracefully across suffix variants (e.g. OILCash# -> OILCash -> USOIL# -> USOIL).
    Ensures symbol is selected in MarketWatch via mt5.symbol_select(symbol, True).
    """
    global _RESOLVED_MT5_SYMBOLS

    if not target_symbol:
        return "GOLD#"

    clean = target_symbol.strip()
    if clean in _RESOLVED_MT5_SYMBOLS:
        return _RESOLVED_MT5_SYMBOLS[clean]

    spec = INSTRUMENT_UNIVERSE.get(clean) or INSTRUMENT_UNIVERSE.get(f"{clean}#")
    aliases_to_try: List[str] = [clean]

    if spec:
        for a in spec.aliases:
            if a not in aliases_to_try:
                aliases_to_try.append(a)

    stripped = clean.rstrip("#")
    variations = [
        stripped,
        f"{stripped}#",
        f"{stripped}m",
        f"{stripped}m#",
        f"{stripped}.raw",
    ]
    for v in variations:
        if v not in aliases_to_try:
            aliases_to_try.append(v)

    try:
        from backend.app.mt5_bridge.mt5_actor import mt5_actor

        def _resolve_in_actor():
            import MetaTrader5 as mt5
            term_info = mt5.terminal_info()
            if term_info is not None:
                for candidate in aliases_to_try:
                    sym_info = mt5.symbol_info(candidate)
                    if sym_info is not None:
                        if not sym_info.visible:
                            mt5.symbol_select(candidate, True)
                        return candidate, getattr(sym_info, "digits", None)
            return None, None

        resolved_cand, resolved_digits = mt5_actor.execute_sync(_resolve_in_actor)
        if resolved_cand:
            _RESOLVED_MT5_SYMBOLS[clean] = resolved_cand
            logger.info(f"Resolved MT5 symbol '{clean}' -> '{resolved_cand}' (digits: {resolved_digits})")
            return resolved_cand
    except Exception as e:
        logger.debug(f"MT5 symbol resolution note for {clean}: {e}")

    _RESOLVED_MT5_SYMBOLS[clean] = clean
    return clean


# Backwards compatibility alias
resolve_marketwatch_symbol = resolve_mt5_symbol


def get_symbol_spec(symbol: str) -> InstrumentSpec:
    """Safely fetch InstrumentSpec with case-insensitive alias and fallback handling."""
    if not symbol:
        return INSTRUMENT_UNIVERSE["GOLD#"]

    raw = symbol.strip()
    if raw in INSTRUMENT_UNIVERSE:
        return INSTRUMENT_UNIVERSE[raw]

    clean = raw.upper()
    if clean in INSTRUMENT_UNIVERSE:
        return INSTRUMENT_UNIVERSE[clean]

    with_hash = f"{clean}#"
    if with_hash in INSTRUMENT_UNIVERSE:
        return INSTRUMENT_UNIVERSE[with_hash]

    stripped = clean.rstrip("#")
    if stripped in INSTRUMENT_UNIVERSE:
        return INSTRUMENT_UNIVERSE[stripped]

    # Case-insensitive key & alias match (handles OILCash#, BRENTCash#, etc.)
    for key, spec in INSTRUMENT_UNIVERSE.items():
        if key.upper() in (clean, with_hash, stripped):
            return spec
        upper_aliases = {a.upper() for a in spec.aliases}
        if clean in upper_aliases or stripped in upper_aliases or with_hash in upper_aliases:
            return spec

    # Default fallback
    return INSTRUMENT_UNIVERSE["GOLD#"]


def is_symbol_trading_open(
    symbol: str, asset_class: Optional[str] = None, ref_time_utc: Optional[datetime] = None
) -> bool:
    """
    Check if market is currently open for symbol.
    - CRYPTO is open 24/7/365.
    - FOREX and COMMODITIES are closed during weekends:
      From Friday 22:00 UTC through Sunday 22:00 UTC.
    """
    spec = get_symbol_spec(symbol)
    effective_class = (asset_class or (spec.asset_class if spec else "FOREX")).upper()

    if effective_class == "CRYPTO":
        return True

    now = ref_time_utc or datetime.now(timezone.utc)
    weekday = now.weekday()  # Monday is 0, Sunday is 6
    hour = now.hour

    # Friday after 22:00 UTC is closed
    if weekday == 4 and hour >= 22:
        return False
    # Saturday is fully closed
    if weekday == 5:
        return False
    # Sunday before 22:00 UTC is closed
    if weekday == 6 and hour < 22:
        return False

    return True


def format_symbol_price(symbol: str, price: Optional[float]) -> str:
    """Format price with exact decimal digits for the symbol."""
    if price is None:
        return "-"
    spec = get_symbol_spec(symbol)
    digits = spec.digits if spec else 2
    try:
        return f"{float(price):.{digits}f}"
    except (ValueError, TypeError):
        return "-"


def get_instruments_by_asset_class(asset_class: str) -> List[InstrumentSpec]:
    """Return all instruments belonging to the given asset class (FOREX, COMMODITIES, CRYPTO)."""
    norm = asset_class.upper()
    return [spec for spec in INSTRUMENT_UNIVERSE.values() if spec.asset_class == norm]


def get_atr_fallback(symbol: str) -> float:
    """Return canonical per-symbol ATR(14) fallback when live/historical ATR cannot be computed."""
    spec = get_symbol_spec(symbol)
    if spec and float(getattr(spec, "atr_fallback", 0.0) or 0.0) > 0:
        return float(spec.atr_fallback)
    return 0.0015


def get_point_size(symbol: str, digits: Optional[int] = None) -> float:
    """Return canonical symbol point/tick size (prefers live digits override if supplied)."""
    if digits is not None and int(digits) > 0:
        return float(10 ** (-int(digits)))
    spec = get_symbol_spec(symbol)
    if spec and float(spec.tick_size) > 0:
        return float(spec.tick_size)
    return 0.0001


def get_default_deviation(symbol: str) -> int:
    """Return canonical MT5 slippage deviation in points for order_send."""
    spec = get_symbol_spec(symbol)
    return int(getattr(spec, "default_deviation", 20) or 20) if spec else 20


def infer_session_tag(dt: Optional[datetime]) -> str:
    """Single source of truth for canonical UTC trading session tag."""
    if not dt:
        return "UNKNOWN"
    h = dt.hour + (dt.minute / 60.0)
    if 0.0 <= h < 7.0:
        return "ASIAN_RANGE"
    if 7.0 <= h < 11.0:
        return "LONDON_OPEN"
    if 12.5 <= h < 16.5:
        return "NY_OVERLAP"
    if 16.5 <= h < 21.0:
        return "NY_AFTERNOON"
    return "OFF_HOURS"


def infer_session_display_name(dt: Optional[datetime]) -> str:
    """Human-readable market session label derived from UTC hour."""
    if not dt:
        return "Unknown"
    hour = dt.hour
    if 0 <= hour < 7:
        return "Tokyo / Asian"
    if 7 <= hour < 12:
        return "London Open"
    if 12 <= hour < 17:
        return "London / NY Overlap"
    if 17 <= hour < 21:
        return "New York Afternoon"
    return "Pacific Rollover"


def is_friday_gap_guard_active(
    symbol: str,
    mode: str = "SWING",
    ref_time_utc: Optional[datetime] = None,
    asset_class: Optional[str] = None,
) -> bool:
    """Return True when Friday >= 18:30 UTC weekend gap guard blocks non-crypto SWING entries."""
    if (mode or "").upper() != "SWING":
        return False
    spec = get_symbol_spec(symbol)
    eff_class = (asset_class or (spec.asset_class if spec else "FOREX")).upper()
    if eff_class not in ("FOREX", "COMMODITIES"):
        return False
    now = ref_time_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.weekday() == 4 and (now.hour > 18 or (now.hour == 18 and now.minute >= 30))


# ==============================================================================
# PAIR x SESSION COMPATIBILITY MATRIX (Evaluated in UTC; IST = UTC + 05:30)
# ==============================================================================
SESSION_COMPATIBILITY_MATRIX: Dict[str, Dict[str, Any]] = {
    "GOLD#": {
        "allowed_windows_utc": [(7 * 60, 15 * 60 + 30)],  # 07:00-15:30 UTC (12:30-21:00 IST)
        "blocked_labels": {
            (0, 7 * 60): "PAUSED · ASIAN GOLD BLOCK",
            (15 * 60 + 30, 24 * 60): "PAUSED · POST-NY GOLD BLOCK",
        },
        "disabled": False,
    },
    "SILVER#": {
        "allowed_windows_utc": [(7 * 60, 15 * 60 + 30)],
        "blocked_labels": {
            (0, 7 * 60): "PAUSED · ASIAN SILVER BLOCK",
            (15 * 60 + 30, 24 * 60): "PAUSED · POST-NY SILVER BLOCK",
        },
        "disabled": False,
    },
    "GBPUSD#": {
        "allowed_windows_utc": [(7 * 60, 12 * 60 + 15), (14 * 60, 16 * 60)],
        "blocked_labels": {
            (0, 7 * 60): "PAUSED · ASIAN GBP BLOCK",
            (12 * 60 + 15, 14 * 60): "PAUSED · US DATA WINDOW",
            (16 * 60, 24 * 60): "PAUSED · LATE NY GBP BLOCK",
        },
        "min_atr_mult": 1.35,
        "disabled": False,
    },
    "GBPJPY#": {
        "allowed_windows_utc": [(7 * 60, 12 * 60 + 15), (14 * 60, 16 * 60)],
        "blocked_labels": {
            (0, 7 * 60): "PAUSED · ASIAN GBP BLOCK",
            (12 * 60 + 15, 14 * 60): "PAUSED · US DATA WINDOW",
            (16 * 60, 24 * 60): "PAUSED · LATE NY GBP BLOCK",
        },
        "min_atr_mult": 1.35,
        "disabled": False,
    },
    "EURUSD#": {
        "allowed_windows_utc": [(7 * 60, 16 * 60)],  # 07:00-16:00 UTC (12:30-21:30 IST)
        "blocked_labels": {
            (0, 7 * 60): "PAUSED · ASIAN DEAD-ZONE",
            (16 * 60, 24 * 60): "PAUSED · NY ROLLOVER/OFF-HOURS",
        },
        "disabled": False,
    },
    "USDCAD#": {
        "allowed_windows_utc": [(7 * 60, 16 * 60)],
        "blocked_labels": {
            (0, 7 * 60): "PAUSED · ASIAN DEAD-ZONE",
            (16 * 60, 24 * 60): "PAUSED · NY ROLLOVER/OFF-HOURS",
        },
        "disabled": False,
    },
    "USDJPY#": {
        "allowed_windows_utc": [(30, 16 * 60)],  # 00:30-16:00 UTC (06:00-21:30 IST)
        "blocked_labels": {
            (0, 30): "PAUSED · NY ROLLOVER",
            (16 * 60, 24 * 60): "PAUSED · POST-NY ROLLOVER",
        },
        "disabled": False,
    },
    "AUDUSD#": {
        "allowed_windows_utc": [(30, 16 * 60)],
        "blocked_labels": {
            (0, 30): "PAUSED · NY ROLLOVER",
            (16 * 60, 24 * 60): "PAUSED · POST-NY ROLLOVER",
        },
        "disabled": False,
    },
    "OILCash#": {
        "allowed_windows_utc": [(1 * 60 + 30, 15 * 60 + 30)],  # 01:30-15:30 UTC (07:00-21:00 IST)
        "blocked_labels": {
            (0, 1 * 60 + 30): "PAUSED · PRE-PIT LIQUIDITY",
            (15 * 60 + 30, 24 * 60): "PAUSED · POST-PIT CLOSE",
        },
        "disabled": False,
    },
    # Same hours as OILCash#. The energy cap allows one open position across the two, and the spread cap still applies.
    "BRENTCash#": {
        "allowed_windows_utc": [(1 * 60 + 30, 15 * 60 + 30)],
        "blocked_labels": {
            (0, 1 * 60 + 30): "PAUSED · PRE-PIT LIQUIDITY",
            (15 * 60 + 30, 24 * 60): "PAUSED · POST-PIT CLOSE",
        },
        "disabled": False,
    },
}

CRYPTO_ROLLOVER_BLOCK_UTC = (21 * 60 + 50, 23 * 60 + 10)  # 21:50-23:10 UTC


def check_session_compatibility(
    symbol: str,
    mode: str = "SCALP",
    ref_time_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Evaluate Pair x Session Compatibility Matrix in UTC.
    Returns dict:
      {
        "allowed": bool,
        "status_label": str,  # e.g. "SESSION ACTIVE" or "PAUSED · ASIAN GOLD BLOCK"
        "reason": str,
        "min_atr_mult": float,
      }
    """
    now = ref_time_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    spec = get_symbol_spec(symbol)
    canon = spec.symbol if spec else symbol
    asset_class = spec.asset_class if spec else "FOREX"
    mins = now.hour * 60 + now.minute
    mode_u = (mode or "SCALP").upper()

    # Friday Weekend Gap Guard for non-crypto SWING entries after 18:30 UTC
    if asset_class in ("FOREX", "COMMODITIES") and mode_u == "SWING":
        if now.weekday() == 4 and mins >= (18 * 60 + 30):
            return {
                "allowed": False,
                "status_label": "PAUSED · FRIDAY GAP GUARD",
                "reason": "Friday Weekend Gap Guard: Blocked non-crypto SWING entry after 18:30 UTC.",
                "min_atr_mult": 1.2,
            }

    # Crypto 24/7 with rollover spread spike block (21:50-23:10 UTC)
    if asset_class == "CRYPTO":
        r_start, r_end = CRYPTO_ROLLOVER_BLOCK_UTC
        if r_start <= mins < r_end:
            return {
                "allowed": False,
                "status_label": "PAUSED · ROLLOVER SPREAD SPIKE",
                "reason": f"Blocked {canon} during daily rollover spread spike (21:50-23:10 UTC).",
                "min_atr_mult": 1.3 if mode_u == "SWING" else 1.2,
            }
        # Low-volume early Asian hours (21:00-00:30 UTC) require >= 1.3 * ATR for SWING
        min_atr = 1.3 if (mode_u == "SWING" and (mins >= 21 * 60 or mins < 30)) else 1.2
        return {
            "allowed": True,
            "status_label": "SESSION ACTIVE · 24/7",
            "reason": "OK",
            "min_atr_mult": min_atr,
        }

    cfg = SESSION_COMPATIBILITY_MATRIX.get(canon)
    if not cfg:
        return {
            "allowed": True,
            "status_label": "SESSION ACTIVE",
            "reason": "OK",
            "min_atr_mult": 1.2,
        }

    if cfg.get("disabled"):
        return {
            "allowed": False,
            "status_label": "DISABLED · CORRELATION CAP",
            "reason": f"{canon} is disabled by default (redundant crude correlation & wider spread).",
            "min_atr_mult": 1.2,
            "disabled": True,
        }

    min_atr = float(cfg.get("min_atr_mult", 1.2))
    for w_start, w_end in cfg.get("allowed_windows_utc", []):
        if w_start <= mins < w_end:
            return {
                "allowed": True,
                "status_label": "SESSION ACTIVE",
                "reason": "OK",
                "min_atr_mult": min_atr,
            }

    # Identify specific blocked label
    label = "PAUSED · TOXIC SESSION"
    for (b_start, b_end), b_label in cfg.get("blocked_labels", {}).items():
        if b_start <= mins < b_end:
            label = b_label
            break

    return {
        "allowed": False,
        "status_label": label,
        "reason": f"{canon} ({mode_u}) blocked at {now.strftime('%H:%M')} UTC: {label}.",
        "min_atr_mult": min_atr,
    }

