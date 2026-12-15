"""OHLCV Data Quality Audit & Gate Reports (AIBrain V5 Module A / Phase 2).

Reuses `ohlcv_cache.validate_ohlcv_dataframe` and extends it with:
  - Spread-outlier checks (negative spreads & extreme spread spikes vs median / symbol max)
  - Detailed structured counts (duplicates, OHLC anomalies, non-positive prices, abnormal gaps, spread outliers)
  - Deterministic SHA-256 `data_hash` for reproducibility
  - MySQL persistence in `data_quality_reports`

The backtester MUST run this audit before using any dataset and refuse data that fails.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.core.instruments import get_symbol_spec
from backend.app.db.models import DataQualityReport
from backend.app.strategy_lab.ohlcv_cache import TF_MINUTES, validate_ohlcv_dataframe

logger = logging.getLogger(__name__)


@dataclass
class QualityReportSummary:
    symbol: str
    timeframe: str
    source: str
    bars_count: int
    start_utc: Optional[str]
    end_utc: Optional[str]
    passed: bool
    duplicate_count: int = 0
    ohlc_anomaly_count: int = 0
    non_positive_count: int = 0
    gap_count: int = 0
    max_gap_hours: float = 0.0
    spread_outlier_count: int = 0
    median_spread_points: float = 0.0
    p95_spread_points: float = 0.0
    issues: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    data_hash: str = ""
    report_id: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _compute_data_hash(df: pd.DataFrame, time_col: str) -> str:
    if df is None or df.empty:
        return ""
    h = hashlib.sha256()
    times = pd.to_datetime(df[time_col], utc=True, errors="coerce")
    h.update(f"n={len(df)}|".encode("utf-8"))
    sample_idx = np.linspace(0, len(df) - 1, min(len(df), 200), dtype=int)
    for idx in sample_idx:
        t_val = times.iloc[idx]
        c_val = df["close"].iloc[idx] if "close" in df.columns else 0.0
        h.update(f"{t_val}|{c_val}|".encode("utf-8"))
    return h.hexdigest()


def generate_data_quality_report(
    df: Optional[pd.DataFrame],
    symbol: str,
    timeframe: str,
    *,
    source: str = "MT5_BROKER",
    db: Optional[Session] = None,
    persist: bool = False,
    allow_auto_sort: bool = False,
    max_gap_bars: int = 200,
    max_spread_outlier_ratio: float = 0.05,
    fail_on_spread_outliers: bool = False,
) -> QualityReportSummary:
    """Run full data-integrity and spread-outlier audit on OHLCV bars and optionally persist to MySQL."""
    tf_u = (timeframe or "M15").strip().upper()
    spec = get_symbol_spec(symbol)
    canon_sym = spec.symbol if (spec and spec.symbol.rstrip("#").upper() == symbol.strip().rstrip("#").upper()) else symbol.strip().upper()
    is_crypto = bool(spec and spec.asset_class.upper() == "CRYPTO")
    spec_max_spread = int(spec.max_spread_points) if spec else 80

    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        summary = QualityReportSummary(
            symbol=canon_sym,
            timeframe=tf_u,
            source=source,
            bars_count=0,
            start_utc=None,
            end_utc=None,
            passed=False,
            issues=["DataFrame is empty or None."],
        )
        if persist and db is not None:
            summary.report_id = _persist_report(db, summary)
        return summary

    # Normalize column aliases (`time_utc` <-> `time`, `spread_points` <-> `spread`)
    work = df.copy()
    time_col = "time_utc" if "time_utc" in work.columns else "time"
    if "time" not in work.columns and "time_utc" in work.columns:
        work["time"] = work["time_utc"]
    if "spread" not in work.columns and "spread_points" in work.columns:
        work["spread"] = work["spread_points"]

    # 1. Reuse core ohlcv_cache integrity validator
    ok_core, core_issues, cleaned = validate_ohlcv_dataframe(
        work,
        timeframe=tf_u,
        allow_auto_sort=allow_auto_sort,
        max_gap_bars=max_gap_bars,
        is_24_7=is_crypto,
    )

    issues: List[str] = list(core_issues)
    warnings: List[str] = []

    # 2. Compute detailed diagnostic counts even when core validation fails
    parsed_time = pd.to_datetime(work["time"], utc=True, errors="coerce") if "time" in work.columns else pd.Series(dtype="datetime64[ns, UTC]")
    valid_times = parsed_time.dropna()
    dup_count = int(parsed_time.duplicated().sum()) if len(parsed_time) else 0

    non_pos_count = 0
    ohlc_anom_count = 0
    if all(c in work.columns for c in ("open", "high", "low", "close")):
        o = pd.to_numeric(work["open"], errors="coerce")
        h = pd.to_numeric(work["high"], errors="coerce")
        l = pd.to_numeric(work["low"], errors="coerce")
        c = pd.to_numeric(work["close"], errors="coerce")
        for s in (o, h, l, c):
            non_pos_count += int((s <= 0).sum()) + int(s.isna().sum())
        eps = 1e-9
        bad_hl = int((h + eps < l).sum())
        bad_h = int((h + eps < pd.concat([o, c], axis=1).max(axis=1)).sum())
        bad_l = int((l - eps > pd.concat([o, c], axis=1).min(axis=1)).sum())
        ohlc_anom_count = bad_hl + bad_h + bad_l

    gap_count = 0
    max_gap_hrs = 0.0
    if tf_u in TF_MINUTES and len(valid_times) >= 3:
        sorted_t = valid_times.sort_values()
        deltas = sorted_t.diff().dt.total_seconds().dropna()
        tf_sec = TF_MINUTES[tf_u] * 60
        # Non-crypto markets have ~50-55h weekends and ~73-98h holiday weekends (Good Friday / Christmas / New Year)
        weekend_allowance_sec = 0 if is_crypto else 100 * 3600
        threshold_sec = max(tf_sec * max_gap_bars, weekend_allowance_sec if not is_crypto else tf_sec * max_gap_bars)
        large_gaps = deltas[deltas > threshold_sec]
        gap_count = int(len(large_gaps))
        if len(deltas) > 0:
            max_gap_hrs = round(float(deltas.max()) / 3600.0, 2)

    # 3. Spread-outlier checks
    spread_col = "spread_points" if "spread_points" in work.columns else ("spread" if "spread" in work.columns else None)
    spread_outlier_count = 0
    median_sp = 0.0
    p95_sp = 0.0
    if spread_col is not None:
        sp = pd.to_numeric(work[spread_col], errors="coerce").fillna(0.0)
        neg_sp = int((sp < 0).sum())
        if neg_sp > 0:
            issues.append(f"Spread anomaly: {neg_sp} bar(s) have negative spread_points.")
            spread_outlier_count += neg_sp
        pos_sp = sp[sp > 0]
        if len(pos_sp) > 0:
            median_sp = round(float(pos_sp.median()), 2)
            p95_sp = round(float(pos_sp.quantile(0.95)), 2)
            outlier_thresh = max(5.0 * median_sp, 3.0 * float(spec_max_spread), 250.0)
            extreme_thresh = max(20.0 * float(spec_max_spread), 2000.0)
            high_outliers = int((sp > outlier_thresh).sum())
            extreme_outliers = int((sp > extreme_thresh).sum())
            spread_outlier_count += high_outliers
            outlier_ratio = high_outliers / max(1, len(sp))
            if extreme_outliers > 0:
                issues.append(
                    f"Extreme spread outlier(s): {extreme_outliers} bar(s) exceeded {extreme_thresh:.0f} pts (max {float(sp.max()):.0f} pts)."
                )
            elif high_outliers > 0:
                msg = (
                    f"Spread outlier(s): {high_outliers} bar(s) ({outlier_ratio*100:.2f}%) exceeded {outlier_thresh:.0f} pts "
                    f"(median {median_sp:.1f}, p95 {p95_sp:.1f})."
                )
                if fail_on_spread_outliers or outlier_ratio > max_spread_outlier_ratio:
                    issues.append(msg)
                else:
                    warnings.append(msg)

    passed = bool(ok_core and len(issues) == 0)
    start_iso = valid_times.min().isoformat() if len(valid_times) else None
    end_iso = valid_times.max().isoformat() if len(valid_times) else None

    summary = QualityReportSummary(
        symbol=canon_sym,
        timeframe=tf_u,
        source=source,
        bars_count=len(work),
        start_utc=start_iso,
        end_utc=end_iso,
        passed=passed,
        duplicate_count=dup_count,
        ohlc_anomaly_count=ohlc_anom_count,
        non_positive_count=non_pos_count,
        gap_count=gap_count,
        max_gap_hours=max_gap_hrs,
        spread_outlier_count=spread_outlier_count,
        median_spread_points=median_sp,
        p95_spread_points=p95_sp,
        issues=issues,
        warnings=warnings,
        data_hash=_compute_data_hash(cleaned if cleaned is not None else work, "time" if cleaned is not None else time_col),
    )

    if persist and db is not None:
        summary.report_id = _persist_report(db, summary)

    return summary


def _persist_report(db: Session, summary: QualityReportSummary) -> int:
    start_dt = pd.to_datetime(summary.start_utc, utc=True).to_pydatetime() if summary.start_utc else None
    end_dt = pd.to_datetime(summary.end_utc, utc=True).to_pydatetime() if summary.end_utc else None
    row = DataQualityReport(
        symbol=summary.symbol,
        timeframe=summary.timeframe,
        source=summary.source,
        bars_count=summary.bars_count,
        start_utc=start_dt,
        end_utc=end_dt,
        passed=summary.passed,
        duplicate_count=summary.duplicate_count,
        ohlc_anomaly_count=summary.ohlc_anomaly_count,
        non_positive_count=summary.non_positive_count,
        gap_count=summary.gap_count,
        max_gap_hours=Decimal(str(round(summary.max_gap_hours, 2))),
        spread_outlier_count=summary.spread_outlier_count,
        median_spread_points=Decimal(str(round(summary.median_spread_points, 2))),
        p95_spread_points=Decimal(str(round(summary.p95_spread_points, 2))),
        issues_json=json.dumps(summary.issues),
        warnings_json=json.dumps(summary.warnings),
        data_hash=summary.data_hash or None,
        created_at_utc=now_utc(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.id
