"""Time-of-Day Spread & Symbol Cost History Service (AIBrain V5 Module A / Phase 2).

Records:
  1. Live tick and historical bar spreads per (symbol, hour_utc, session_tag) in `spread_cost_profiles`.
  2. Broker commission per lot and swap long/short/3-day-swap from MT5 `symbol_info`
     (strictly via `mt5_actor`) in `symbol_cost_specs`.

Backtests query time-of-day spreads from this service instead of a single constant spread
whenever recorded history is available.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.core.instruments import get_symbol_spec, infer_session_tag, resolve_marketwatch_symbol
from backend.app.db.models import SpreadCostProfile, SymbolCostSpec
from backend.app.db.session import SessionLocal
from backend.app.mt5_bridge.mt5_actor import mt5_actor

logger = logging.getLogger(__name__)


def _canon_sym(symbol: str) -> str:
    spec = get_symbol_spec(symbol)
    if spec and spec.symbol.rstrip("#").upper() == symbol.strip().rstrip("#").upper():
        return spec.symbol
    return symbol.strip().upper()


class CostHistoryService:
    """Manages time-of-day spread profiles and broker commission/swap cost specs."""

    def __init__(self) -> None:
        # Lightweight cache: (canon_symbol, hour_utc) -> median_spread_points
        self._tod_cache: Dict[Tuple[str, int], float] = {}
        self._cost_spec_cache: Dict[str, Dict[str, Any]] = {}

    def clear_cache(self) -> None:
        self._tod_cache.clear()
        self._cost_spec_cache.clear()

    def record_live_spread_tick(
        self,
        db: Optional[Session],
        symbol: str,
        spread_points: float,
        timestamp_utc: Optional[datetime] = None,
        commit: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Update running spread statistics for (symbol, hour_utc, session_tag) from a live tick."""
        sp = float(spread_points or 0.0)
        if sp <= 0:
            return None

        ts = timestamp_utc or now_utc()
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        hour_u = int(ts.hour)
        session = infer_session_tag(ts)
        canon = _canon_sym(symbol)

        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            row = (
                db.query(SpreadCostProfile)
                .filter_by(symbol=canon, hour_utc=hour_u, session_tag=session)
                .first()
            )
            if row is None:
                row = SpreadCostProfile(
                    symbol=canon,
                    hour_utc=hour_u,
                    session_tag=session,
                    sample_count=1,
                    mean_spread_points=Decimal(str(round(sp, 2))),
                    median_spread_points=Decimal(str(round(sp, 2))),
                    p95_spread_points=Decimal(str(round(sp, 2))),
                    max_spread_points=Decimal(str(round(sp, 2))),
                    source="LIVE_TICK",
                )
                db.add(row)
            else:
                n_prev = int(row.sample_count or 0)
                n_new = n_prev + 1
                prev_mean = float(row.mean_spread_points or sp)
                new_mean = ((prev_mean * n_prev) + sp) / n_new
                prev_med = float(row.median_spread_points or sp)
                # Exponentially weighted median approximation for streaming ticks
                alpha = min(0.20, 2.0 / (n_new + 1.0))
                new_med = prev_med + alpha * (sp - prev_med)
                prev_p95 = float(row.p95_spread_points or sp)
                new_p95 = max(prev_p95, sp) if sp > prev_p95 else (prev_p95 * 0.98 + sp * 0.02)
                new_max = max(float(row.max_spread_points or 0.0), sp)

                row.sample_count = n_new
                row.mean_spread_points = Decimal(str(round(new_mean, 2)))
                row.median_spread_points = Decimal(str(round(new_med, 2)))
                row.p95_spread_points = Decimal(str(round(new_p95, 2)))
                row.max_spread_points = Decimal(str(round(new_max, 2)))
                row.source = "LIVE_TICK"

            if commit:
                db.commit()
            self._tod_cache[(canon, hour_u)] = float(row.median_spread_points)
            return {
                "symbol": canon,
                "hour_utc": hour_u,
                "session_tag": session,
                "sample_count": int(row.sample_count),
                "median_spread_points": float(row.median_spread_points),
                "p95_spread_points": float(row.p95_spread_points),
            }
        finally:
            if close_db:
                db.close()

    def ingest_bar_spreads(
        self,
        db: Session,
        symbol: str,
        df: pd.DataFrame,
        source: str = "BACKFILL",
        commit: bool = True,
    ) -> int:
        """Aggregate real bar spreads by (hour_utc, session_tag) into `spread_cost_profiles`."""
        if df is None or df.empty:
            return 0
        time_col = "time_utc" if "time_utc" in df.columns else ("time" if "time" in df.columns else None)
        sp_col = "spread_points" if "spread_points" in df.columns else ("spread" if "spread" in df.columns else None)
        if not time_col or not sp_col:
            return 0

        work = pd.DataFrame({
            "t": pd.to_datetime(df[time_col], utc=True, errors="coerce"),
            "sp": pd.to_numeric(df[sp_col], errors="coerce"),
        }).dropna()
        work = work[work["sp"] > 0]
        if work.empty:
            return 0

        canon = _canon_sym(symbol)
        work["hour_utc"] = work["t"].dt.hour.astype(int)
        work["session_tag"] = [infer_session_tag(ts.to_pydatetime()) for ts in work["t"]]

        updated_buckets = 0
        for (hour_u, sess), grp in work.groupby(["hour_utc", "session_tag"]):
            vals = grp["sp"].to_numpy(dtype=float)
            if len(vals) == 0:
                continue
            mean_v = round(float(np.mean(vals)), 2)
            med_v = round(float(np.median(vals)), 2)
            p95_v = round(float(np.quantile(vals, 0.95)), 2)
            max_v = round(float(np.max(vals)), 2)

            row = (
                db.query(SpreadCostProfile)
                .filter_by(symbol=canon, hour_utc=int(hour_u), session_tag=str(sess))
                .first()
            )
            if row is None:
                row = SpreadCostProfile(
                    symbol=canon,
                    hour_utc=int(hour_u),
                    session_tag=str(sess),
                    sample_count=int(len(vals)),
                    mean_spread_points=Decimal(str(mean_v)),
                    median_spread_points=Decimal(str(med_v)),
                    p95_spread_points=Decimal(str(p95_v)),
                    max_spread_points=Decimal(str(max_v)),
                    source=source,
                )
                db.add(row)
            else:
                row.sample_count = int(len(vals))
                row.mean_spread_points = Decimal(str(mean_v))
                row.median_spread_points = Decimal(str(med_v))
                row.p95_spread_points = Decimal(str(p95_v))
                row.max_spread_points = Decimal(str(max_v))
                row.source = source
            self._tod_cache[(canon, int(hour_u))] = med_v
            updated_buckets += 1

        if commit and updated_buckets > 0:
            db.commit()
        return updated_buckets

    def get_tod_spread_points(
        self,
        symbol: str,
        dt_utc: Optional[datetime] = None,
        db: Optional[Session] = None,
        use_cache: bool = True,
    ) -> Optional[float]:
        """Return recorded time-of-day median spread (points) for (symbol, hour_utc), or None if absent."""
        if dt_utc is None:
            return None
        ts = dt_utc if dt_utc.tzinfo else dt_utc.replace(tzinfo=timezone.utc)
        hour_u = int(ts.hour)
        canon = _canon_sym(symbol)
        key = (canon, hour_u)
        if use_cache and key in self._tod_cache:
            return self._tod_cache[key]

        close_db = False
        if db is None:
            try:
                db = SessionLocal()
                close_db = True
            except Exception:
                return None

        try:
            rows = (
                db.query(SpreadCostProfile)
                .filter(
                    SpreadCostProfile.symbol == canon,
                    SpreadCostProfile.hour_utc == hour_u,
                )
                .all()
            )
            if not rows:
                return None
            # Weighted average of median spreads across session tags for this hour
            total_w = sum(max(1, int(r.sample_count or 1)) for r in rows)
            val = sum(float(r.median_spread_points or 0.0) * max(1, int(r.sample_count or 1)) for r in rows) / total_w
            if val > 0:
                val = round(val, 2)
                self._tod_cache[key] = val
                return val
            return None
        except Exception:
            return None
        finally:
            if close_db and db is not None:
                db.close()

    def get_tod_profile_table(self, db: Session, symbol: str) -> List[Dict[str, Any]]:
        """Return full 24-hour ToD spread profile rows for a symbol."""
        canon = _canon_sym(symbol)
        rows = (
            db.query(SpreadCostProfile)
            .filter_by(symbol=canon)
            .order_by(SpreadCostProfile.hour_utc.asc(), SpreadCostProfile.session_tag.asc())
            .all()
        )
        return [
            {
                "symbol": r.symbol,
                "hour_utc": r.hour_utc,
                "session_tag": r.session_tag,
                "sample_count": r.sample_count,
                "mean_spread_points": float(r.mean_spread_points),
                "median_spread_points": float(r.median_spread_points),
                "p95_spread_points": float(r.p95_spread_points),
                "max_spread_points": float(r.max_spread_points),
                "source": r.source,
            }
            for r in rows
        ]

    def upsert_symbol_cost_spec(
        self,
        db: Session,
        *,
        symbol: str,
        commission_per_lot_usd: float = 0.0,
        swap_long: float = 0.0,
        swap_short: float = 0.0,
        three_day_swap_day: int = 2,
        contract_size: float = 100.0,
        tick_size: float = 0.01,
        tick_value: float = 1.0,
        digits: int = 2,
        source: str = "MT5_SYMBOL_INFO",
        commit: bool = True,
    ) -> Dict[str, Any]:
        canon = _canon_sym(symbol)
        row = db.query(SymbolCostSpec).filter_by(symbol=canon).first()
        if row is None:
            row = SymbolCostSpec(symbol=canon)
            db.add(row)
        row.commission_per_lot_usd = Decimal(str(round(float(commission_per_lot_usd), 4)))
        row.swap_long = Decimal(str(round(float(swap_long), 4)))
        row.swap_short = Decimal(str(round(float(swap_short), 4)))
        row.three_day_swap_day = int(three_day_swap_day)
        row.contract_size = Decimal(str(round(float(contract_size), 4)))
        row.tick_size = Decimal(str(round(float(tick_size), 6)))
        row.tick_value = Decimal(str(round(float(tick_value), 6)))
        row.digits = int(digits)
        row.source = source
        if commit:
            db.commit()
        out = {
            "symbol": canon,
            "commission_per_lot_usd": float(row.commission_per_lot_usd),
            "swap_long": float(row.swap_long),
            "swap_short": float(row.swap_short),
            "three_day_swap_day": int(row.three_day_swap_day),
            "contract_size": float(row.contract_size),
            "tick_size": float(row.tick_size),
            "tick_value": float(row.tick_value),
            "digits": int(row.digits),
            "source": row.source,
        }
        self._cost_spec_cache[canon] = out
        return out

    async def snapshot_symbol_cost_from_mt5(
        self,
        db: Session,
        symbol: str,
        commission_per_lot_usd: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Read live symbol swap/contract/tick specs strictly via `mt5_actor` and persist to `symbol_cost_specs`."""
        canon = _canon_sym(symbol)
        mw_sym = resolve_marketwatch_symbol(canon)
        clean = canon.rstrip("#")
        cands = list(dict.fromkeys([mw_sym, canon, clean, f"{clean}#"]))

        def _read_info():
            import MetaTrader5 as mt5
            if not mt5.terminal_info():
                return None
            for s in cands:
                inf = mt5.symbol_info(s)
                if inf is not None:
                    return {
                        "swap_long": float(getattr(inf, "swap_long", 0.0) or 0.0),
                        "swap_short": float(getattr(inf, "swap_short", 0.0) or 0.0),
                        "three_day_swap_day": int(getattr(inf, "swap_rollover3days", 3) or 3),
                        "contract_size": float(getattr(inf, "trade_contract_size", 100.0) or 100.0),
                        "tick_size": float(getattr(inf, "trade_tick_size", 0.01) or 0.01),
                        "tick_value": float(getattr(inf, "trade_tick_value", 1.0) or 1.0),
                        "digits": int(getattr(inf, "digits", 2) or 2),
                    }
            return None

        info = await mt5_actor.run_quote(_read_info)
        if not info:
            return None

        # MT5 swap_rollover3days uses 3=Wednesday (Sunday=0), whereas Python weekday() uses 2=Wednesday
        mt5_day = info["three_day_swap_day"]
        py_day = 2 if mt5_day in (2, 3) else max(0, min(6, mt5_day - 1))

        return self.upsert_symbol_cost_spec(
            db,
            symbol=canon,
            commission_per_lot_usd=float(commission_per_lot_usd or 0.0),
            swap_long=info["swap_long"],
            swap_short=info["swap_short"],
            three_day_swap_day=py_day,
            contract_size=info["contract_size"],
            tick_size=info["tick_size"],
            tick_value=info["tick_value"],
            digits=info["digits"],
            source="MT5_SYMBOL_INFO",
        )

    def get_symbol_cost_spec(self, symbol: str, db: Optional[Session] = None) -> Optional[Dict[str, Any]]:
        canon = _canon_sym(symbol)
        if canon in self._cost_spec_cache:
            return dict(self._cost_spec_cache[canon])
        close_db = False
        if db is None:
            try:
                db = SessionLocal()
                close_db = True
            except Exception:
                return None
        try:
            row = db.query(SymbolCostSpec).filter_by(symbol=canon).first()
            if row is None:
                return None
            out = {
                "symbol": row.symbol,
                "commission_per_lot_usd": float(row.commission_per_lot_usd),
                "swap_long": float(row.swap_long),
                "swap_short": float(row.swap_short),
                "three_day_swap_day": int(row.three_day_swap_day),
                "contract_size": float(row.contract_size),
                "tick_size": float(row.tick_size),
                "tick_value": float(row.tick_value),
                "digits": int(row.digits),
                "source": row.source,
            }
            self._cost_spec_cache[canon] = out
            return dict(out)
        except Exception:
            return None
        finally:
            if close_db and db is not None:
                db.close()


cost_history_service = CostHistoryService()
