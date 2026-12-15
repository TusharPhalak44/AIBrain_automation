"""Test-Only Synthetic & Random-Walk OHLCV Generators (STRICTLY INSIDE backend/tests/).

Production code (`backend/app/`) MUST NEVER import this module (enforced by AST test).
Used strictly for Phase 4 anti-overfitting acceptance tests:
  1. `generate_random_walk_ohlcv`: pure martingale random walk (zero edge) across arbitrary seeds.
  2. `generate_planted_edge_ohlcv` + `PlantedEdgeTestStrategy`: deterministic planted structural
     edge on top of random-walk noise to verify the Strategy Factory discovers true edges.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd

from backend.app.execution.strategy_protocol import Signal, validate_strategy_params


def _weekday_bar_times(start_utc: datetime, n_bars: int, freq_min: int = 15) -> List[datetime]:
    """Generate monotonically increasing UTC bar timestamps skipping weekends (Sat/Sun)."""
    out: List[datetime] = []
    cur = start_utc
    step = timedelta(minutes=freq_min)
    while len(out) < n_bars:
        if cur.weekday() < 5:  # Mon-Fri
            out.append(cur)
        cur += step
    return out


def generate_random_walk_ohlcv(
    *,
    n_bars: int = 3600,
    seed: int = 42,
    start_price: float = 2600.0,
    bar_vol: float = 2.2,
    freq_min: int = 15,
    spread_points: int = 20,
    start_utc: Optional[datetime] = None,
) -> pd.DataFrame:
    """Generate a pure zero-drift geometric random-walk OHLCV DataFrame passing data quality checks."""
    rng = np.random.default_rng(int(seed))
    t0 = start_utc or datetime(2025, 1, 2, 0, 0, tzinfo=timezone.utc)
    times = _weekday_bar_times(t0, n_bars, freq_min=freq_min)

    closes = np.empty(n_bars, dtype=float)
    opens = np.empty(n_bars, dtype=float)
    highs = np.empty(n_bars, dtype=float)
    lows = np.empty(n_bars, dtype=float)
    vols = rng.integers(80, 350, size=n_bars)

    price = float(start_price)
    deltas = rng.normal(loc=0.0, scale=float(bar_vol), size=n_bars)
    wick_up = np.abs(rng.normal(loc=0.0, scale=float(bar_vol) * 0.5, size=n_bars))
    wick_dn = np.abs(rng.normal(loc=0.0, scale=float(bar_vol) * 0.5, size=n_bars))

    for i in range(n_bars):
        o = price
        c = max(50.0, o + deltas[i])
        h = max(o, c) + wick_up[i]
        l = max(10.0, min(o, c) - wick_dn[i])
        opens[i] = round(o, 2)
        highs[i] = round(h, 2)
        lows[i] = round(l, 2)
        closes[i] = round(c, 2)
        price = c

    return pd.DataFrame(
        {
            "time": pd.to_datetime(times, utc=True),
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "tick_volume": vols.astype(int),
            "spread": np.full(n_bars, int(spread_points), dtype=int),
            "real_volume": np.zeros(n_bars, dtype=int),
        }
    )


def generate_planted_edge_ohlcv(
    *,
    n_bars: int = 5600,
    seed: int = 101,
    start_price: float = 2600.0,
    bar_vol: float = 1.6,
    freq_min: int = 15,
    spread_points: int = 18,
    event_interval: int = 24,
    start_utc: Optional[datetime] = None,
) -> pd.DataFrame:
    """Generate a 6+ month OHLCV series with a planted repeatable bullish sweep-rebound edge.

    Every `event_interval` bars (with small jitter), prints a sharp down-flush bar
    (`low` dipping `~2.4 * bar_vol` below open, closing back near open — a clean liquidity sweep)
    followed by a clean multi-bar bullish expansion (`+6.5 * bar_vol` net over the next 6 bars)
    while staying well above the sweep low. Spans >= 6 calendar months so IS (>=100 trades),
    WF OOS (>=100 trades across 3 folds), monthly <=30% cap, stress test, and Holdout (>=30 trades)
    are all honestly exercised.
    """
    rng = np.random.default_rng(int(seed))
    t0 = start_utc or datetime(2025, 1, 2, 0, 0, tzinfo=timezone.utc)
    times = _weekday_bar_times(t0, n_bars, freq_min=freq_min)

    opens = np.empty(n_bars, dtype=float)
    highs = np.empty(n_bars, dtype=float)
    lows = np.empty(n_bars, dtype=float)
    closes = np.empty(n_bars, dtype=float)
    vols = rng.integers(100, 260, size=n_bars)

    price = float(start_price)
    i = 0
    next_event = 40

    while i < n_bars:
        if i == next_event and i + 8 < n_bars:
            # 1. Trigger bar: sharp sell-side sweep with high tick volume + bullish close
            o = price
            sweep_low = o - 3.0 * bar_vol
            c = o + 0.6 * bar_vol
            h = c + 0.3 * bar_vol
            opens[i] = round(o, 2)
            highs[i] = round(h, 2)
            lows[i] = round(sweep_low, 2)
            closes[i] = round(c, 2)
            vols[i] = 650
            price = c
            i += 1

            # 2. Follow-through expansion over next 6 bars (75% clean winners, 25% stopped losers -> realistic WR & positive E[R])
            is_winner = (next_event // event_interval) % 4 != 0
            for k in range(6):
                o_k = price
                if is_winner:
                    step_up = 2.6 * bar_vol + float(rng.normal(0.0, 0.25 * bar_vol))
                    c_k = o_k + max(1.2 * bar_vol, step_up)
                    h_k = c_k + 0.5 * bar_vol
                    l_k = o_k - 0.25 * bar_vol
                else:
                    step_dn = 2.4 * bar_vol + float(rng.normal(0.0, 0.25 * bar_vol))
                    c_k = max(50.0, o_k - max(1.0 * bar_vol, step_dn))
                    h_k = o_k + 0.3 * bar_vol
                    l_k = max(20.0, c_k - 0.5 * bar_vol)
                opens[i] = round(o_k, 2)
                highs[i] = round(h_k, 2)
                lows[i] = round(l_k, 2)
                closes[i] = round(c_k, 2)
                price = c_k
                i += 1

            next_event = i + event_interval + int(rng.integers(-2, 3))
        else:
            o = price
            # Mild mean-reverting noise around baseline so price stays realistic
            drift = (start_price - price) * 0.005
            delta = float(rng.normal(drift, bar_vol * 0.65))
            c = max(100.0, o + delta)
            h = max(o, c) + abs(float(rng.normal(0.0, bar_vol * 0.35)))
            l = max(50.0, min(o, c) - abs(float(rng.normal(0.0, bar_vol * 0.35))))
            opens[i] = round(o, 2)
            highs[i] = round(h, 2)
            lows[i] = round(l, 2)
            closes[i] = round(c, 2)
            price = c
            i += 1

    return pd.DataFrame(
        {
            "time": pd.to_datetime(times, utc=True),
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "tick_volume": vols.astype(int),
            "spread": np.full(n_bars, int(spread_points), dtype=int),
            "real_volume": np.zeros(n_bars, dtype=int),
        }
    )


class PlantedEdgeTestStrategy:
    """Test-only Strategy Protocol implementation matching the planted sweep-rebound signature."""

    id: str = "planted_edge_test_v1"
    params_schema: Dict[str, Dict[str, Any]] = {
        "wick_atr_min": {"type": "float", "min": 0.6, "max": 2.4, "step": 0.3, "default": 1.2},
        "vol_mult_min": {"type": "float", "min": 1.2, "max": 3.0, "step": 0.3, "default": 1.8},
        "entry_type": {"type": "choice", "choices": ["MARKET"], "default": "MARKET"},
    }

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        p = validate_strategy_params(self.params_schema, params)
        df = bars.get("M15")
        if df is None:
            df = next(iter(bars.values()), None)
        if df is None or len(df) < 20:
            return None
        cur = df.iloc[-1]
        o = float(cur["open"])
        l = float(cur["low"])
        c = float(cur["close"])
        v = float(cur.get("tick_volume", 100.0))
        avg_v = float(df["tick_volume"].iloc[-16:-1].mean()) if "tick_volume" in df.columns else 100.0
        cur_atr = float(features.get("m15_atr_14") or 1.0)
        if cur_atr <= 0 or avg_v <= 0:
            return None

        lower_wick = min(o, c) - l
        if c > o and lower_wick >= p["wick_atr_min"] * cur_atr and (v / avg_v) >= p["vol_mult_min"]:
            inv = round(l - 0.5 * cur_atr, 2)
            return Signal(
                direction="BUY",
                entry_type="MARKET",
                entry_price=c,
                invalidation_price=inv,
                reason="Planted sell-side liquidity sweep + high-volume bullish close.",
                archetype="PLANTED_SWEEP_TEST",
                mode="SCALP",
                strategy_id=self.id,
            )
        return None
