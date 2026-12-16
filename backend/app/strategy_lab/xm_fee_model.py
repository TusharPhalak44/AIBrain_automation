"""XM Global Brokerage Fee, Contract Specs & Friction Engine.

Accurately models:
1. Exact instrument specs from MySQL (or XM Ultra Low defaults).
2. Bid/Ask spread deduction based on historical bar spread.
3. Realistic execution slippage (Metals/Forex vs Crypto CFDs).
4. Overnight swap with Wednesday 3x triple-swap accounting.
5. Zero commission for XM Ultra Low / Standard accounts.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any, Dict, Optional
from backend.app.core.clock_sync import get_broker_time
from backend.app.core.instruments import INSTRUMENT_UNIVERSE
from backend.app.db.session import SessionLocal
from backend.app.db.models import TradingPairBot

logger = logging.getLogger(__name__)

# Build complete XM Fallback specs from centralized SSOT INSTRUMENT_UNIVERSE
XM_FALLBACK_SPECS: Dict[str, Dict[str, Any]] = {}
for _sym, _spec in INSTRUMENT_UNIVERSE.items():
    _entry = {
        "asset_class": _spec.asset_class,
        "contract_size": _spec.contract_size,
        "tick_size": _spec.tick_size,
        "tick_value": _spec.tick_value,
        "digits": _spec.digits,
        "volume_min": _spec.volume_min,
        "volume_step": _spec.volume_step,
        "swap_long": _spec.swap_long,
        "swap_short": _spec.swap_short,
        "three_day_swap_day": _spec.three_day_swap_day,
        "default_slippage_pts": _spec.default_slippage_points,
        "default_spread_pts": _spec.default_spread_points,
    }
    XM_FALLBACK_SPECS[_sym] = _entry
    # Also register without '#'
    XM_FALLBACK_SPECS[_sym.rstrip("#")] = _entry


@dataclass
class SymbolSpec:
    symbol: str
    asset_class: str
    contract_size: float
    tick_size: float
    tick_value: float
    digits: int
    volume_min: float
    volume_step: float
    swap_long: float
    swap_short: float
    three_day_swap_day: int
    default_slippage_pts: int
    default_spread_pts: int


def swap_points_to_usd_per_lot(swap_points: float, spec: "SymbolSpec") -> float:
    """Money value per lot per night of an MT5 swap quoted in points."""
    if not spec.tick_size:
        return 0.0
    point = 10.0 ** -int(spec.digits)
    return float(swap_points) * point * float(spec.tick_value) / float(spec.tick_size)


class XMFeeEngine:
    """Calculates realistic XM trading costs, swap, spread, and net PnL."""

    def __init__(self, session=None):
        self._session = session

    def get_symbol_spec(self, symbol: str) -> SymbolSpec:
        """Load instrument specs from MySQL TradingPairBot or fallback defaults."""
        from backend.app.core.instruments import get_symbol_spec as get_core_spec
        core_spec = get_core_spec(symbol)
        sym = core_spec.symbol if core_spec else symbol.upper()
        # Check fallback dict case-insensitively first for default values
        fallback = (
            XM_FALLBACK_SPECS.get(sym)
            or XM_FALLBACK_SPECS.get(f"{sym.rstrip('#')}#")
            or next((v for k, v in XM_FALLBACK_SPECS.items() if k.upper() == sym.upper()), None)
            or XM_FALLBACK_SPECS.get("GOLD#")
        )

        db_ctx = self._session if self._session is not None else None
        if db_ctx is not None:
            pair = db_ctx.query(TradingPairBot).filter(
                (TradingPairBot.symbol == sym) | (TradingPairBot.symbol == f"{sym}#")
            ).first()
        else:
            with SessionLocal() as db:
                pair = db.query(TradingPairBot).filter(
                    (TradingPairBot.symbol == sym) | (TradingPairBot.symbol == f"{sym}#")
                ).first()

        if pair:
            return SymbolSpec(
                symbol=pair.symbol,
                asset_class=pair.asset_class,
                contract_size=float(pair.contract_size),
                tick_size=float(pair.tick_size),
                tick_value=float(pair.tick_value),
                digits=pair.digits,
                volume_min=float(pair.volume_min),
                volume_step=float(pair.volume_step),
                swap_long=float(pair.swap_long) if float(pair.swap_long) != 0.0 else fallback["swap_long"],
                swap_short=float(pair.swap_short) if float(pair.swap_short) != 0.0 else fallback["swap_short"],
                three_day_swap_day=2 if pair.three_day_swap_day in (2, 3) else pair.three_day_swap_day,
                default_slippage_pts=15 if pair.asset_class == "CRYPTO" else 2,
                default_spread_pts=int(pair.max_spread_points * 0.6) if pair.max_spread_points else fallback["default_spread_pts"],
            )

        # Fallback if pair not yet seeded
        return SymbolSpec(
            symbol=sym,
            asset_class=fallback["asset_class"],
            contract_size=fallback["contract_size"],
            tick_size=fallback["tick_size"],
            tick_value=fallback["tick_value"],
            digits=fallback["digits"],
            volume_min=fallback["volume_min"],
            volume_step=fallback["volume_step"],
            swap_long=fallback["swap_long"],
            swap_short=fallback["swap_short"],
            three_day_swap_day=fallback["three_day_swap_day"],
            default_slippage_pts=fallback["default_slippage_pts"],
            default_spread_pts=fallback["default_spread_pts"],
        )

    def calculate_swap(
        self,
        symbol_spec: SymbolSpec,
        direction: str,
        lots: float,
        entry_time: datetime,
        exit_time: datetime,
        broker_offset_sec: int = 7200,
    ) -> float:
        """
        Calculate total overnight swap cost.
        Applies swap per lot per night crossing 00:00 broker server time.
        Applies 3x swap multiplier on three_day_swap_day (Wednesday, weekday=2).
        """
        if exit_time <= entry_time or lots <= 0:
            return 0.0

        # Convert timestamps to broker server time perspective
        broker_entry = get_broker_time(entry_time, offset_sec=broker_offset_sec)
        broker_exit = get_broker_time(exit_time, offset_sec=broker_offset_sec)

        # Find first midnight crossing after entry
        current_midnight = broker_entry.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

        # XM/MT5 swap rates are quoted in POINTS (SYMBOL_SWAP_MODE_POINTS). Convert to account
        # currency per lot: points * point_size * (tick_value / tick_size).
        swap_points = symbol_spec.swap_long if direction.upper() == "BUY" else symbol_spec.swap_short
        swap_rate_per_lot = swap_points_to_usd_per_lot(swap_points, symbol_spec)
        total_swap = 0.0

        while current_midnight <= broker_exit:
            # Check day of the week for 3x triple swap
            # Wednesday night crossing to Thursday: weekday 2
            multiplier = 3.0 if current_midnight.weekday() == symbol_spec.three_day_swap_day else 1.0
            nightly_swap = swap_rate_per_lot * lots * multiplier
            total_swap += nightly_swap
            current_midnight += timedelta(days=1)

        return round(total_swap, 2)

    def calculate_trade_friction(
        self,
        symbol: str,
        direction: str,
        lots: float,
        entry_price: float,
        exit_price: float,
        entry_time: datetime,
        exit_time: datetime,
        bar_spread_points: int = 0,
        slippage_points: Optional[int] = None,
        commission_per_lot: float = 0.0,
        broker_offset_sec: int = 7200,
        symbol_spec: Optional[SymbolSpec] = None,
    ) -> Dict[str, float]:
        """
        Compute comprehensive fee-adjusted trade accounting:
        - Gross PnL
        - Spread Cost
        - Slippage Cost
        - Swap Cost
        - Commission
        - Net Realized PnL
        """
        spec = symbol_spec if symbol_spec is not None else self.get_symbol_spec(symbol)
        dir_mult = 1.0 if direction.upper() == "BUY" else -1.0

        # 1. Gross Price Delta PnL
        price_diff = (exit_price - entry_price) * dir_mult
        ticks = price_diff / spec.tick_size
        gross_pnl = ticks * spec.tick_value * lots

        # 2. Spread Cost (prefer bar spread -> recorded time-of-day spread -> symbol default)
        tod_spread_pts = None
        if bar_spread_points <= 0 and entry_time is not None:
            try:
                from backend.app.data_layer.cost_history import cost_history_service
                tod_spread_pts = cost_history_service.get_tod_spread_points(
                    symbol=symbol, dt_utc=entry_time, db=self._session
                )
            except Exception:
                tod_spread_pts = None
        spread_pts = (
            float(bar_spread_points)
            if bar_spread_points > 0
            else (float(tod_spread_pts) if (tod_spread_pts is not None and tod_spread_pts > 0) else float(spec.default_spread_pts))
        )
        spread_price = spread_pts * spec.tick_size
        spread_cost = (spread_pts * spec.tick_value) * lots

        # 3. Slippage Cost (entry + exit friction)
        slip_pts = slippage_points if slippage_points is not None else spec.default_slippage_pts
        slippage_cost = (slip_pts * 2 * spec.tick_value) * lots

        # 4. Overnight Swap Cost
        swap_cost = self.calculate_swap(
            symbol_spec=spec,
            direction=direction,
            lots=lots,
            entry_time=entry_time,
            exit_time=exit_time,
            broker_offset_sec=broker_offset_sec,
        )

        # 5. Commission Cost (use recorded SymbolCostSpec commission when caller leaves default 0.0)
        eff_comm_per_lot = float(commission_per_lot or 0.0)
        if eff_comm_per_lot <= 0.0:
            try:
                from backend.app.data_layer.cost_history import cost_history_service
                rec_spec = cost_history_service.get_symbol_cost_spec(symbol=symbol, db=self._session)
                if rec_spec and float(rec_spec.get("commission_per_lot_usd", 0.0) or 0.0) > 0:
                    eff_comm_per_lot = float(rec_spec["commission_per_lot_usd"])
            except Exception:
                pass
        comm_cost = eff_comm_per_lot * lots

        # Net Realized PnL = Gross - Spread - Slippage + Swap - Commission
        net_pnl = gross_pnl - spread_cost - slippage_cost + swap_cost - comm_cost

        return {
            "gross_pnl": round(gross_pnl, 2),
            "spread_cost": round(spread_cost, 2),
            "slippage_cost": round(slippage_cost, 2),
            "swap_cost": round(swap_cost, 2),
            "commission": round(comm_cost, 2),
            "net_pnl": round(net_pnl, 2),
            "spread_points": spread_pts,
            "slippage_points": slip_pts,
        }


xm_fee_engine = XMFeeEngine()

