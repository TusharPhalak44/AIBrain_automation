"""Multi-Asset High-Liquidity Instrument Universe & MT5 MarketWatch Auto-Resolver.

Re-exports from backend.app.core.instruments for unified SSOT.
"""

from backend.app.core.instruments import (
    InstrumentSpec,
    INSTRUMENT_UNIVERSE,
    ALL_SYMBOLS,
    resolve_mt5_symbol,
    resolve_marketwatch_symbol,
    get_symbol_spec,
    get_atr_fallback,
    get_point_size,
    get_default_deviation,
    infer_session_tag,
    infer_session_display_name,
    is_friday_gap_guard_active,
    is_symbol_trading_open,
    format_symbol_price,
    get_instruments_by_asset_class,
    SESSION_COMPATIBILITY_MATRIX,
    check_session_compatibility,
)

__all__ = [
    "InstrumentSpec",
    "INSTRUMENT_UNIVERSE",
    "ALL_SYMBOLS",
    "resolve_mt5_symbol",
    "resolve_marketwatch_symbol",
    "get_symbol_spec",
    "get_atr_fallback",
    "get_point_size",
    "get_default_deviation",
    "infer_session_tag",
    "infer_session_display_name",
    "is_friday_gap_guard_active",
    "is_symbol_trading_open",
    "format_symbol_price",
    "get_instruments_by_asset_class",
    "SESSION_COMPATIBILITY_MATRIX",
    "check_session_compatibility",
]
