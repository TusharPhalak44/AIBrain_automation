"""Versioned Parquet Historical Market Bar Store (AIBrain V5 Module A / Phase 2).

Partition layout:
    <base_dir>/<SAFE_SYMBOL>/<TIMEFRAME>/<YEAR>.parquet

Canonical columns (Plan Section 3.1):
    symbol, timeframe, time_utc, open, high, low, close,
    tick_volume, spread_points, source, ingested_at

Strict invariants:
  - Real broker data only (NEVER generates synthetic or random candles).
  - All timestamps stored strictly in true UTC (converted from MT5 broker server time
    via `clock_sync.mt5_epochs_to_utc`; broker offset tracked in `clock_sync`).
  - All MetaTrader5 `copy_rates_range` calls execute strictly through `mt5_actor`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
import pandas as pd
import pyarrow  # noqa: F401  # ensure C++ extension types register once at module import
import pyarrow.parquet  # noqa: F401
from pandas.core.arrays.arrow import extension_types as _pd_arrow_ext  # noqa: F401
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import get_bar_time_offset_sec, mt5_epochs_to_utc, now_utc
from backend.app.core.config import DATA_DIR
from backend.app.core.instruments import get_symbol_spec, resolve_marketwatch_symbol
from backend.app.mt5_bridge.mt5_actor import mt5_actor

logger = logging.getLogger(__name__)

DEFAULT_PARQUET_DIR = DATA_DIR / "market_bars"

SUPPORTED_TIMEFRAMES: Tuple[str, ...] = ("M1", "M5", "M15", "M30", "H1", "H2", "H4", "D1")

BAR_COLUMNS: Tuple[str, ...] = (
    "symbol",
    "timeframe",
    "time_utc",
    "open",
    "high",
    "low",
    "close",
    "tick_volume",
    "spread_points",
    "source",
    "ingested_at",
)

MT5_TIMEFRAME_MAP: Dict[str, int] = {
    "M1": 1,
    "M5": 5,
    "M15": 15,
    "M30": 30,
    "H1": 16385,
    "H2": 16386,
    "H4": 16388,
    "D1": 16408,
}

# Safe chunk sizes (in days) so MT5 copy_rates_range stays fast and never truncates bars
CHUNK_DAYS_BY_TF: Dict[str, int] = {
    "M1": 14,
    "M5": 45,
    "M15": 90,
    "M30": 180,
    "H1": 365,
    "H2": 365,
    "H4": 365,
    "D1": 1095,
}


def _safe_symbol_dir(symbol: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_#-]", "_", symbol.strip().upper())
    return clean.replace("#", "_HASH")


def _canonical_symbol(symbol: str) -> str:
    spec = get_symbol_spec(symbol)
    if spec and spec.symbol.rstrip("#").upper() == symbol.strip().rstrip("#").upper():
        return spec.symbol
    return symbol.strip().upper()


def normalize_bars_dataframe(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str,
    source: str = "MT5_BROKER",
    ingested_at: Optional[datetime] = None,
) -> pd.DataFrame:
    """Normalize any OHLCV DataFrame into the canonical 11-column UTC Parquet schema."""
    if df is None or df.empty:
        return pd.DataFrame(columns=list(BAR_COLUMNS))

    tf_u = timeframe.strip().upper()
    if tf_u not in SUPPORTED_TIMEFRAMES:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Supported: {SUPPORTED_TIMEFRAMES}")

    out = df.copy()
    if "time_utc" not in out.columns:
        if "time" in out.columns:
            out["time_utc"] = out["time"]
        else:
            raise ValueError("Input DataFrame must contain 'time_utc' or 'time'.")

    out["time_utc"] = pd.to_datetime(out["time_utc"], utc=True, errors="coerce")
    out = out.dropna(subset=["time_utc"])

    for col in ("open", "high", "low", "close"):
        if col not in out.columns:
            raise ValueError(f"Input DataFrame missing required OHLC column '{col}'.")
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("float64")

    if "tick_volume" not in out.columns:
        out["tick_volume"] = pd.to_numeric(out.get("real_volume", 0), errors="coerce").fillna(0)
    out["tick_volume"] = pd.to_numeric(out["tick_volume"], errors="coerce").fillna(0).astype("int64")

    if "spread_points" not in out.columns:
        if "spread" in out.columns:
            out["spread_points"] = out["spread"]
        else:
            out["spread_points"] = 0
    out["spread_points"] = pd.to_numeric(out["spread_points"], errors="coerce").fillna(0).astype("int32")

    canon_sym = _canonical_symbol(symbol)
    ts_ingested = pd.Timestamp(ingested_at or now_utc()).tz_convert("UTC")

    out["symbol"] = canon_sym
    out["timeframe"] = tf_u
    out["source"] = str(source or "MT5_BROKER")
    out["ingested_at"] = ts_ingested

    out = out[list(BAR_COLUMNS)].drop_duplicates(subset=["time_utc"], keep="last")
    out = out.sort_values("time_utc").reset_index(drop=True)
    return out


_MULTI_HOUR_TF_SECONDS = {"H2": 7200, "H4": 14400, "D1": 86400}


def drop_repeated_overlapping_bars(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """Drop the second copy of a multi-hour candle that was stored again under a shifted label.

    Backfills made under different broker clock offsets stored each H4 candle twice, one hour apart, so
    every H4 indicator saw each candle twice. A copy is identical in OHLC and starts before the previous
    candle ended; the stored files are left as they are.
    """
    tf_sec = _MULTI_HOUR_TF_SECONDS.get(str(timeframe).upper())
    if tf_sec is None or len(df) < 2:
        return df
    gap = df["time_utc"].diff().dt.total_seconds()
    same = (df[["open", "high", "low", "close"]].diff().abs() < 1e-9).all(axis=1)
    return df[~(same & (gap < tf_sec))]


class ParquetBarStore:
    """Year-partitioned Parquet historical bar store for M1..D1 UTC bars."""

    def __init__(self, base_dir: Optional[Path] = None):
        self.base_dir = Path(base_dir) if base_dir is not None else DEFAULT_PARQUET_DIR
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _partition_dir(self, symbol: str, timeframe: str) -> Path:
        return self.base_dir / _safe_symbol_dir(_canonical_symbol(symbol)) / timeframe.strip().upper()

    def _partition_path(self, symbol: str, timeframe: str, year: int) -> Path:
        return self._partition_dir(symbol, timeframe) / f"{int(year)}.parquet"

    def save_bars(
        self,
        symbol: str,
        timeframe: str,
        df: pd.DataFrame,
        source: str = "MT5_BROKER",
        ingested_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Persist bars partitioned by symbol/timeframe/year with atomic deduplicated merge."""
        norm = normalize_bars_dataframe(df, symbol=symbol, timeframe=timeframe, source=source, ingested_at=ingested_at)
        if norm.empty:
            return {"symbol": _canonical_symbol(symbol), "timeframe": timeframe.upper(), "rows_written": 0, "files": []}

        pdir = self._partition_dir(symbol, timeframe)
        pdir.mkdir(parents=True, exist_ok=True)

        written_files: List[str] = []
        total_rows = 0
        norm["_year"] = norm["time_utc"].dt.year

        for year, grp in norm.groupby("_year"):
            part_df = grp.drop(columns=["_year"]).reset_index(drop=True)
            path = self._partition_path(symbol, timeframe, int(year))

            if path.exists():
                try:
                    existing = pd.read_parquet(path)
                    existing["time_utc"] = pd.to_datetime(existing["time_utc"], utc=True)
                    part_df = pd.concat([existing, part_df], ignore_index=True)
                    part_df = (
                        part_df.drop_duplicates(subset=["time_utc"], keep="last")
                        .sort_values("time_utc")
                        .reset_index(drop=True)
                    )
                except Exception as exc:
                    logger.warning(f"Could not merge existing parquet {path}: {exc}")

            tmp_path = path.with_suffix(".parquet.tmp")
            part_df[list(BAR_COLUMNS)].to_parquet(tmp_path, index=False, engine="pyarrow", compression="snappy")
            os.replace(tmp_path, path)
            written_files.append(str(path))
            total_rows += len(part_df)

        return {
            "symbol": _canonical_symbol(symbol),
            "timeframe": timeframe.strip().upper(),
            "rows_written": total_rows,
            "files": written_files,
            "start_utc": norm["time_utc"].iloc[0].isoformat(),
            "end_utc": norm["time_utc"].iloc[-1].isoformat(),
        }

    def load_bars(
        self,
        symbol: str,
        timeframe: str,
        start_utc: Optional[Any] = None,
        end_utc: Optional[Any] = None,
        as_ohlcv_compat: bool = False,
    ) -> pd.DataFrame:
        """Load UTC bars across year partitions for (symbol, timeframe) with optional UTC date bounds."""
        tf_u = timeframe.strip().upper()
        if tf_u not in SUPPORTED_TIMEFRAMES:
            raise ValueError(f"Unsupported timeframe '{timeframe}'. Supported: {SUPPORTED_TIMEFRAMES}")

        pdir = self._partition_dir(symbol, tf_u)
        if not pdir.exists():
            # Try alternate suffix form
            alt = symbol.strip().upper().rstrip("#")
            for cand in (alt, f"{alt}#"):
                alt_dir = self.base_dir / _safe_symbol_dir(cand) / tf_u
                if alt_dir.exists():
                    pdir = alt_dir
                    break

        if not pdir.exists():
            return pd.DataFrame(columns=list(BAR_COLUMNS))

        start_ts = pd.to_datetime(start_utc, utc=True) if start_utc is not None else None
        end_ts = pd.to_datetime(end_utc, utc=True) if end_utc is not None else None

        frames: List[pd.DataFrame] = []
        for pf in sorted(pdir.glob("*.parquet")):
            try:
                year = int(pf.stem)
                if start_ts is not None and year < start_ts.year:
                    continue
                if end_ts is not None and year > end_ts.year:
                    continue
            except ValueError:
                pass
            frames.append(pd.read_parquet(pf))

        if not frames:
            return pd.DataFrame(columns=list(BAR_COLUMNS))

        df = pd.concat(frames, ignore_index=True)
        df["time_utc"] = pd.to_datetime(df["time_utc"], utc=True)
        df = df.drop_duplicates(subset=["time_utc"], keep="last").sort_values("time_utc")
        df = drop_repeated_overlapping_bars(df, tf_u)

        if start_ts is not None:
            df = df[df["time_utc"] >= start_ts]
        if end_ts is not None:
            df = df[df["time_utc"] <= end_ts]

        df = df.reset_index(drop=True)
        if as_ohlcv_compat and not df.empty:
            df["time"] = df["time_utc"]
            df["spread"] = df["spread_points"]
        return df

    def list_inventory(self) -> List[Dict[str, Any]]:
        """List all stored (symbol, timeframe) Parquet partitions with bar counts and UTC spans."""
        if not self.base_dir.exists():
            return []
        inventory: List[Dict[str, Any]] = []
        for sym_dir in sorted(p for p in self.base_dir.iterdir() if p.is_dir()):
            for tf_dir in sorted(p for p in sym_dir.iterdir() if p.is_dir()):
                files = sorted(tf_dir.glob("*.parquet"))
                if not files:
                    continue
                total_rows = 0
                total_bytes = 0
                min_t = None
                max_t = None
                canon_sym = sym_dir.name.replace("_HASH", "#")
                for pf in files:
                    total_bytes += pf.stat().st_size
                    try:
                        sub = pd.read_parquet(pf, columns=["symbol", "time_utc"])
                        if not sub.empty:
                            canon_sym = str(sub["symbol"].iloc[0])
                            total_rows += len(sub)
                            t0 = pd.to_datetime(sub["time_utc"].iloc[0], utc=True)
                            t1 = pd.to_datetime(sub["time_utc"].iloc[-1], utc=True)
                            min_t = t0 if min_t is None else min(min_t, t0)
                            max_t = t1 if max_t is None else max(max_t, t1)
                    except Exception:
                        continue
                inventory.append({
                    "symbol": canon_sym,
                    "timeframe": tf_dir.name,
                    "years": [f.stem for f in files],
                    "bars_count": total_rows,
                    "earliest_bar_utc": min_t.isoformat() if min_t is not None else None,
                    "latest_bar_utc": max_t.isoformat() if max_t is not None else None,
                    "coverage_days": round((max_t - min_t).total_seconds() / 86400.0, 2) if (min_t is not None and max_t is not None) else 0.0,
                    "start_utc": min_t.isoformat() if min_t is not None else None,
                    "end_utc": max_t.isoformat() if max_t is not None else None,
                    "size_kb": round(total_bytes / 1024.0, 2),
                })
        return inventory

    async def backfill_from_mt5(
        self,
        symbol: str,
        timeframes: Iterable[str] = SUPPORTED_TIMEFRAMES,
        years: float = 3.0,
        end_utc: Optional[datetime] = None,
        db: Optional[Session] = None,
        record_costs: bool = True,
        run_quality_report: bool = True,
    ) -> Dict[str, Any]:
        """Backfill real historical bars from MT5 `copy_rates_range` in UTC chunks strictly via `mt5_actor`."""
        from backend.app.data_layer.cost_history import cost_history_service
        from backend.app.data_layer.data_quality import generate_data_quality_report

        end_dt = end_utc or now_utc()
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        start_dt = end_dt - timedelta(days=int(round(max(0.01, float(years)) * 365.25)))
        offset_sec = get_bar_time_offset_sec()
        canon_sym = _canonical_symbol(symbol)
        mw_sym = resolve_marketwatch_symbol(canon_sym)
        clean_sym = canon_sym.rstrip("#")
        ordered_candidates = list(dict.fromkeys([mw_sym, canon_sym, clean_sym, f"{clean_sym}#"]))

        results_by_tf: Dict[str, Any] = {}

        for tf in timeframes:
            tf_u = str(tf).strip().upper()
            if tf_u not in SUPPORTED_TIMEFRAMES:
                raise ValueError(f"Unsupported timeframe '{tf}'.")
            tf_const = MT5_TIMEFRAME_MAP[tf_u]
            chunk_days = CHUNK_DAYS_BY_TF.get(tf_u, 90)

            chunk_frames: List[pd.DataFrame] = []
            chunks_fetched = 0
            cursor = start_dt

            while cursor < end_dt:
                chunk_end = min(end_dt, cursor + timedelta(days=chunk_days))
                # MT5 copy_rates_range expects broker-server wall clock naive datetimes
                broker_from = (cursor + timedelta(seconds=offset_sec)).replace(tzinfo=None)
                broker_to = (chunk_end + timedelta(seconds=offset_sec)).replace(tzinfo=None)

                def _fetch_chunk(b_from=broker_from, b_to=broker_to, tfc=tf_const):
                    import MetaTrader5 as mt5
                    if not mt5.terminal_info():
                        return None
                    for cand in ordered_candidates:
                        mt5.symbol_select(cand, True)
                        rates = mt5.copy_rates_range(cand, tfc, b_from, b_to)
                        if rates is not None and len(rates) > 0:
                            df_raw = pd.DataFrame(rates)
                            df_raw["time_utc"] = mt5_epochs_to_utc(df_raw["time"], offset_sec=offset_sec)
                            if "spread" in df_raw.columns and "spread_points" not in df_raw.columns:
                                df_raw["spread_points"] = df_raw["spread"]
                            return df_raw
                    return None

                chunk_df = await mt5_actor.run_quote(_fetch_chunk)
                chunks_fetched += 1
                if chunk_df is not None and not chunk_df.empty:
                    chunk_frames.append(chunk_df)
                cursor = chunk_end

            if not chunk_frames:
                results_by_tf[tf_u] = {
                    "bars_fetched": 0,
                    "bars_stored": 0,
                    "chunks": chunks_fetched,
                    "requested_years": float(years),
                    "actual_years": 0.0,
                    "coverage_days": 0.0,
                    "actual_earliest_utc": None,
                    "actual_latest_utc": None,
                    "partial_history": True,
                    "partial_history_notice": (
                        f"Broker returned 0 bars for {canon_sym} {tf_u} over requested {years:.2f}y window "
                        f"({start_dt.date()} -> {end_dt.date()})."
                    ),
                    "saved": None,
                    "quality_passed": False,
                    "error": "No real bars returned from MT5 for requested window.",
                }
                continue

            combined = pd.concat(chunk_frames, ignore_index=True)
            saved_meta = self.save_bars(canon_sym, tf_u, combined, source="MT5_BROKER")
            stored_df = self.load_bars(canon_sym, tf_u)

            actual_earliest = pd.to_datetime(stored_df["time_utc"].iloc[0], utc=True) if not stored_df.empty else None
            actual_latest = pd.to_datetime(stored_df["time_utc"].iloc[-1], utc=True) if not stored_df.empty else None
            coverage_days = (
                round((actual_latest - actual_earliest).total_seconds() / 86400.0, 2)
                if (actual_earliest is not None and actual_latest is not None)
                else 0.0
            )
            actual_years = round(coverage_days / 365.25, 3)
            requested_days = float(years) * 365.25
            # Broker often retains less than 3y of M1/M5 bars: report actual earliest bar transparently
            partial_history = bool(actual_earliest is not None and (actual_earliest.to_pydatetime() > start_dt + timedelta(days=7)))
            partial_notice = (
                f"Broker history for {canon_sym} {tf_u} starts at {actual_earliest.isoformat()} "
                f"({coverage_days:.1f} days / {actual_years:.2f}y vs requested {years:.2f}y / {requested_days:.0f}d)."
                if partial_history and actual_earliest is not None
                else None
            )
            if partial_notice:
                logger.info(f"[BACKFILL PARTIAL HISTORY] {partial_notice}")

            qr_dict = None
            qr_passed = True
            if run_quality_report:
                qr = generate_data_quality_report(
                    stored_df,
                    symbol=canon_sym,
                    timeframe=tf_u,
                    source="MT5_BROKER",
                    db=db,
                    persist=db is not None,
                )
                qr_dict = qr.to_dict()
                qr_passed = qr.passed

            if record_costs and db is not None and tf_u in ("M1", "M5", "M15", "H1"):
                try:
                    cost_history_service.ingest_bar_spreads(db, canon_sym, stored_df, source=f"BACKFILL_{tf_u}")
                except Exception as ce:
                    logger.debug(f"Bar spread ingestion note for {canon_sym} {tf_u}: {ce}")

            results_by_tf[tf_u] = {
                "bars_fetched": len(combined),
                "bars_stored": len(stored_df),
                "chunks": chunks_fetched,
                "requested_years": float(years),
                "actual_years": actual_years,
                "coverage_days": coverage_days,
                "actual_earliest_utc": actual_earliest.isoformat() if actual_earliest is not None else None,
                "actual_latest_utc": actual_latest.isoformat() if actual_latest is not None else None,
                "partial_history": partial_history,
                "partial_history_notice": partial_notice,
                "saved": saved_meta,
                "quality_passed": qr_passed,
                "quality_report": qr_dict,
            }

        # Snapshot commission & swap specs from live MT5 symbol_info via mt5_actor
        cost_spec_res = None
        if record_costs and db is not None:
            try:
                cost_spec_res = await cost_history_service.snapshot_symbol_cost_from_mt5(db, canon_sym)
            except Exception as se:
                logger.debug(f"Symbol cost snapshot note for {canon_sym}: {se}")

        return {
            "symbol": canon_sym,
            "broker_offset_sec": offset_sec,
            "requested_start_utc": start_dt.isoformat(),
            "requested_end_utc": end_dt.isoformat(),
            "timeframes": results_by_tf,
            "symbol_cost_spec": cost_spec_res,
        }


parquet_bar_store = ParquetBarStore()
