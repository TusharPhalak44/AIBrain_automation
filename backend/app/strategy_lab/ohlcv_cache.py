"""Local OHLCV History Cache & Data Integrity Validator (Phase 3.4 & Phase 6.5).

Strict invariants:
- NEVER generates synthetic or random-walk candles.
- Stores real MT5 or user-uploaded OHLCV history locally as gzipped CSV under
  backend/app/data/ohlcv_cache/ so backtests can run deterministically offline.
- Validates OHLCV integrity (required columns, monotonic timestamps, no duplicates,
  no NaN/non-positive prices, valid High >= max(O,C) and Low <= min(O,C), gap detection).
"""

import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

logger = logging.getLogger(__name__)

# NOTE: bars cached in the legacy "ohlcv_cache" folder carry BROKER SERVER-TIME labels (2-3h ahead of UTC).
# New bars are stored with true-UTC labels in this separate folder so the two can never be mixed.
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "ohlcv_cache_utc"

TF_MINUTES = {
    "M1": 1,
    "M5": 5,
    "M15": 15,
    "M30": 30,
    "H1": 60,
    "H2": 120,
    "H4": 240,
    "D1": 1440,
}

PANDAS_RESAMPLE_MAP = {
    "M1": "1min",
    "M5": "5min",
    "M15": "15min",
    "M30": "30min",
    "H1": "1h",
    "H2": "2h",
    "H4": "4h",
    "D1": "1D",
}


def _safe_filename(symbol: str, timeframe: str) -> str:
    clean_sym = re.sub(r"[^A-Za-z0-9_#-]", "_", symbol.upper())
    clean_tf = re.sub(r"[^A-Za-z0-9]", "", timeframe.upper())
    return f"{clean_sym}__{clean_tf}.csv.gz"


def validate_ohlcv_dataframe(
    df: Optional[pd.DataFrame],
    timeframe: Optional[str] = None,
    allow_auto_sort: bool = False,
    max_gap_bars: int = 200,
    is_24_7: bool = False,
) -> Tuple[bool, List[str], Optional[pd.DataFrame]]:
    """
    Validate OHLCV DataFrame for data integrity before backtesting.
    Detects:
      1. Missing required columns (time, open, high, low, close)
      2. Unparseable / NaT timestamps
      3. Duplicate timestamps
      4. Non-monotonic (out-of-order) timestamps (rejected unless allow_auto_sort=True)
      5. NaN / non-positive OHLC prices
      6. OHLC structural anomalies (high < low, high < max(O,C), low > min(O,C))
      7. Large timestamp gaps (excluding normal Forex/Metal weekend closures)
    """
    issues: List[str] = []
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return False, ["DataFrame is empty or None."], None

    required = ["time", "open", "high", "low", "close"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        return False, [f"Missing required OHLCV columns: {missing}"], None

    out = df.copy()
    try:
        out["time"] = pd.to_datetime(out["time"], utc=True, errors="coerce")
    except Exception as exc:
        return False, [f"Failed to parse 'time' column: {exc}"], None

    nat_count = int(out["time"].isna().sum())
    if nat_count > 0:
        issues.append(f"Found {nat_count} unparseable/NaT timestamp(s).")

    # Duplicate timestamps
    dup_count = int(out["time"].duplicated().sum())
    if dup_count > 0:
        issues.append(f"Found {dup_count} duplicate timestamp(s).")

    # Monotonic check (strictly increasing)
    valid_times = out["time"].dropna()
    if len(valid_times) >= 2 and not valid_times.is_monotonic_increasing:
        if allow_auto_sort:
            out = out.sort_values("time").reset_index(drop=True)
        else:
            issues.append("Timestamps are non-monotonic (out of chronological order).")

    # Numeric OHLC check
    for col in ["open", "high", "low", "close"]:
        out[col] = pd.to_numeric(out[col], errors="coerce")
        nan_c = int(out[col].isna().sum())
        if nan_c > 0:
            issues.append(f"Column '{col}' contains {nan_c} NaN/non-numeric value(s).")
        non_pos = int((out[col] <= 0).sum())
        if non_pos > 0:
            issues.append(f"Column '{col}' contains {non_pos} non-positive price(s).")

    # Structural OHLC anomalies (allow tiny floating-point tolerance 1e-9)
    eps = 1e-9
    bad_hl = int((out["high"] + eps < out["low"]).sum())
    bad_h = int((out["high"] + eps < out[["open", "close"]].max(axis=1)).sum())
    bad_l = int((out["low"] - eps > out[["open", "close"]].min(axis=1)).sum())
    if bad_hl > 0:
        issues.append(f"OHLC anomaly: {bad_hl} bar(s) have high < low.")
    if bad_h > 0:
        issues.append(f"OHLC anomaly: {bad_h} bar(s) have high < max(open, close).")
    if bad_l > 0:
        issues.append(f"OHLC anomaly: {bad_l} bar(s) have low > min(open, close).")

    # Gap detection when timeframe is specified
    if timeframe and timeframe.upper() in TF_MINUTES and len(valid_times) >= 3 and valid_times.is_monotonic_increasing:
        tf_sec = TF_MINUTES[timeframe.upper()] * 60
        deltas = valid_times.diff().dt.total_seconds().dropna()
        # Non-crypto markets routinely have ~50-55h weekends and ~73-98h 3-to-4-day holiday weekends
        # (Good Friday, Christmas, New Year: e.g. Thu 20:45 UTC -> Sun 23:00 UTC = 74.25h).
        weekend_allowance_sec = 0 if is_24_7 else 100 * 3600
        threshold_sec = max(tf_sec * max_gap_bars, weekend_allowance_sec if not is_24_7 else tf_sec * max_gap_bars)
        large_gaps = deltas[deltas > threshold_sec]
        if len(large_gaps) > 0:
            max_gap_hrs = float(large_gaps.max()) / 3600.0
            issues.append(
                f"Detected {len(large_gaps)} abnormal timestamp gap(s) on {timeframe.upper()} (max gap {max_gap_hrs:.1f}h)."
            )

    if "spread" not in out.columns:
        out["spread"] = 0
    if "tick_volume" not in out.columns:
        out["tick_volume"] = 100

    if issues:
        return False, issues, None

    return True, [], out.reset_index(drop=True)


def save_ohlcv_cache(symbol: str, timeframe: str, df: pd.DataFrame, cache_dir: Optional[Path] = None) -> Path:
    """Persist validated OHLCV history to local gzipped CSV cache (merges with existing bars)."""
    target_dir = cache_dir or CACHE_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / _safe_filename(symbol, timeframe)

    to_save = df.copy()
    to_save["time"] = pd.to_datetime(to_save["time"], utc=True)

    if path.exists():
        try:
            existing = pd.read_csv(path, compression="gzip")
            existing["time"] = pd.to_datetime(existing["time"], utc=True)
            to_save = pd.concat([existing, to_save], ignore_index=True)
            to_save = to_save.drop_duplicates(subset=["time"], keep="last").sort_values("time").reset_index(drop=True)
        except Exception as exc:
            logger.warning(f"Could not merge existing OHLCV cache {path.name}: {exc}")

    keep_cols = [c for c in ["time", "open", "high", "low", "close", "tick_volume", "spread"] if c in to_save.columns]
    to_save[keep_cols].to_csv(path, index=False, compression="gzip")
    return path


def load_ohlcv_cache(
    symbol: str,
    timeframe: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    cache_dir: Optional[Path] = None,
) -> Optional[pd.DataFrame]:
    """Load cached historical OHLCV bars for symbol/timeframe with optional UTC date slicing."""
    target_dir = cache_dir or CACHE_DIR
    candidates = [symbol.upper(), f"{symbol.upper().rstrip('#')}#", symbol.upper().rstrip("#")]
    path = None
    for sym in candidates:
        cand = target_dir / _safe_filename(sym, timeframe)
        if cand.exists():
            path = cand
            break

    if path is None:
        return None

    try:
        df = pd.read_csv(path, compression="gzip")
        df["time"] = pd.to_datetime(df["time"], utc=True)
        df = df.sort_values("time").reset_index(drop=True)
        if date_from:
            dt_from = pd.to_datetime(date_from, utc=True)
            df = df[df["time"] >= dt_from]
        if date_to:
            dt_to = pd.to_datetime(date_to, utc=True)
            df = df[df["time"] <= dt_to]
        return df.reset_index(drop=True) if not df.empty else None
    except Exception as exc:
        logger.warning(f"Failed loading cached OHLCV {path.name}: {exc}")
        return None


def list_cached_ohlcv(cache_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return inventory of locally cached real OHLCV datasets."""
    target_dir = cache_dir or CACHE_DIR
    if not target_dir.exists():
        return []
    entries: List[Dict[str, Any]] = []
    for p in sorted(target_dir.glob("*.csv.gz")):
        stem = p.name.replace(".csv.gz", "")
        parts = stem.split("__")
        if len(parts) != 2:
            continue
        sym, tf = parts[0], parts[1]
        try:
            df = pd.read_csv(p, compression="gzip", usecols=["time"])
            entries.append({
                "symbol": sym,
                "timeframe": tf,
                "bars_count": len(df),
                "start_utc": str(df["time"].iloc[0]) if len(df) else None,
                "end_utc": str(df["time"].iloc[-1]) if len(df) else None,
                "size_kb": round(p.stat().st_size / 1024.0, 1),
            })
        except Exception:
            continue
    return entries


def resample_ohlcv(df: pd.DataFrame, target_tf: str) -> pd.DataFrame:
    """
    Deterministically aggregate real lower-timeframe OHLCV bars into a higher timeframe
    (e.g., M15 -> H1, H2, H4, D1) using standard left-closed/left-labeled bars.
    Never invents prices where source bars do not exist.
    """
    rule = PANDAS_RESAMPLE_MAP.get(target_tf.upper())
    if not rule or df is None or df.empty:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "tick_volume", "spread"])

    tmp = df.copy()
    tmp["time"] = pd.to_datetime(tmp["time"], utc=True)
    tmp = tmp.set_index("time").sort_index()
    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
    }
    if "tick_volume" in tmp.columns:
        agg["tick_volume"] = "sum"
    if "spread" in tmp.columns:
        agg["spread"] = "median"

    res = tmp.resample(rule, label="left", closed="left").agg(agg).dropna(subset=["open", "high", "low", "close"])
    res = res.reset_index()
    if "tick_volume" not in res.columns:
        res["tick_volume"] = 100
    if "spread" not in res.columns:
        res["spread"] = 0
    return res
