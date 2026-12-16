"""Swap rates are MT5 points; fee model must convert them to USD per lot."""
from datetime import datetime, timezone

from backend.app.strategy_lab.xm_fee_model import SymbolSpec, XMFeeEngine, swap_points_to_usd_per_lot


def _spec(sym, digits, tick_size, tick_value, swap):
    return SymbolSpec(symbol=sym, asset_class="X", contract_size=1.0, tick_size=tick_size, tick_value=tick_value,
                      digits=digits, volume_min=0.01, volume_step=0.01, swap_long=swap, swap_short=swap,
                      three_day_swap_day=2, default_slippage_pts=0, default_spread_pts=0)


def test_crypto_swap_points_not_treated_as_usd():
    btc = _spec("BTCUSD#", 2, 0.01, 0.01, -2000.0)
    assert swap_points_to_usd_per_lot(-2000.0, btc) == -20.0  # was -2000 (100x)


def test_gold_and_jpy_swap_conversion():
    assert swap_points_to_usd_per_lot(-30.0, _spec("GOLD#", 2, 0.01, 1.0, 0)) == -30.0
    assert round(swap_points_to_usd_per_lot(10.0, _spec("USDJPY#", 3, 0.001, 0.67, 0)), 4) == 6.7


def test_calculate_swap_one_night_uses_converted_rate():
    btc = _spec("BTCUSD#", 2, 0.01, 0.01, -2000.0)
    eng = XMFeeEngine(session=object())
    # Monday 12:00 -> Tuesday 12:00 UTC: one broker midnight, not the triple day
    cost = eng.calculate_swap(btc, "BUY", 1.0, datetime(2026, 12, 14, 12, tzinfo=timezone.utc),
                              datetime(2026, 12, 15, 12, tzinfo=timezone.utc))
    assert cost == -20.0


def test_calculate_trade_friction_uses_passed_symbol_spec():
    custom = _spec("GOLD#", 2, 0.01, 1.0, -45.0)
    eng = XMFeeEngine(session=None)
    # Passing symbol_spec must honor its overridden swap_long instead of re-fetching DB/fallback
    res = eng.calculate_trade_friction(
        symbol="GOLD#",
        direction="BUY",
        lots=1.0,
        entry_price=2600.00,
        exit_price=2601.00,
        entry_time=datetime(2026, 12, 14, 12, tzinfo=timezone.utc),
        exit_time=datetime(2026, 12, 15, 12, tzinfo=timezone.utc),
        bar_spread_points=10,
        slippage_points=0,
        commission_per_lot=0.0,
        symbol_spec=custom,
    )
    assert res["swap_cost"] == -45.0
    assert res["gross_pnl"] == 100.0
    assert res["spread_cost"] == 10.0
    assert res["net_pnl"] == 45.0

