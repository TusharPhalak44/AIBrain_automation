"""V5 Module A Data Layer Routes — Parquet Backfill, Quality Reports, Cost History & Historical News."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.app.ai_brain.news_guard import news_guard
from backend.app.data_layer.bar_store import SUPPORTED_TIMEFRAMES, parquet_bar_store
from backend.app.data_layer.cost_history import cost_history_service
from backend.app.db.models import DataQualityReport
from backend.app.db.session import get_db

router = APIRouter(prefix="/data", tags=["Data Layer"])


class BackfillRequest(BaseModel):
    symbol: str = Field(..., description="Target XM MT5 symbol e.g. GOLD#, EURUSD#")
    timeframes: List[str] = Field(default_factory=lambda: list(SUPPORTED_TIMEFRAMES))
    years: float = Field(default=3.0, ge=0.05, le=10.0)


class HistoricalNewsItem(BaseModel):
    event_time_utc: str
    currency: str
    title: str
    impact: str = "HIGH"
    forecast: Optional[str] = None
    previous: Optional[str] = None


class HistoricalNewsImportRequest(BaseModel):
    events: List[HistoricalNewsItem]


@router.get("/inventory")
def get_parquet_inventory():
    """List all locally stored UTC Parquet bar partitions (symbol/timeframe/year)."""
    return {
        "supported_timeframes": list(SUPPORTED_TIMEFRAMES),
        "partitions": parquet_bar_store.list_inventory(),
    }


@router.post("/backfill")
async def trigger_mt5_backfill(payload: BackfillRequest, db: Session = Depends(get_db)):
    """Backfill real UTC broker bars from MT5 via mt5_actor into year-partitioned Parquet."""
    try:
        res = await parquet_bar_store.backfill_from_mt5(
            symbol=payload.symbol,
            timeframes=payload.timeframes,
            years=payload.years,
            db=db,
            record_costs=True,
            run_quality_report=True,
        )
        return res
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Backfill error: {exc}")


@router.get("/quality-reports")
def list_data_quality_reports(
    symbol: Optional[str] = Query(None),
    timeframe: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Return persisted OHLCV data quality audit reports."""
    import json

    q = db.query(DataQualityReport)
    if symbol:
        clean = symbol.rstrip("#").upper()
        q = q.filter(
            (DataQualityReport.symbol == symbol.upper())
            | (DataQualityReport.symbol == f"{clean}#")
            | (DataQualityReport.symbol == clean)
        )
    if timeframe:
        q = q.filter(DataQualityReport.timeframe == timeframe.upper())
    rows = q.order_by(DataQualityReport.created_at_utc.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "symbol": r.symbol,
            "timeframe": r.timeframe,
            "source": r.source,
            "bars_count": r.bars_count,
            "start_utc": r.start_utc.isoformat() if r.start_utc else None,
            "end_utc": r.end_utc.isoformat() if r.end_utc else None,
            "passed": bool(r.passed),
            "duplicate_count": r.duplicate_count,
            "ohlc_anomaly_count": r.ohlc_anomaly_count,
            "non_positive_count": r.non_positive_count,
            "gap_count": r.gap_count,
            "max_gap_hours": float(r.max_gap_hours),
            "spread_outlier_count": r.spread_outlier_count,
            "median_spread_points": float(r.median_spread_points),
            "p95_spread_points": float(r.p95_spread_points),
            "issues": json.loads(r.issues_json) if r.issues_json else [],
            "warnings": json.loads(r.warnings_json) if r.warnings_json else [],
            "data_hash": r.data_hash,
            "created_at_utc": r.created_at_utc.isoformat() if r.created_at_utc else None,
        }
        for r in rows
    ]


@router.get("/spread-profile/{symbol}")
def get_spread_profile(symbol: str, db: Session = Depends(get_db)):
    """Return recorded time-of-day spread profile (hour_utc x session_tag) for a symbol."""
    return {
        "symbol": symbol.upper(),
        "profiles": cost_history_service.get_tod_profile_table(db, symbol),
        "cost_spec": cost_history_service.get_symbol_cost_spec(symbol, db=db),
    }


@router.post("/news/historical")
def import_historical_news(payload: HistoricalNewsImportRequest, db: Session = Depends(get_db)):
    """Import historical Tier-1 macro news events for exact backtest/live blackout parity."""
    inserted = news_guard.ingest_historical_events(
        db,
        [e.model_dump() for e in payload.events],
        commit=True,
    )
    return {"inserted": inserted, "received": len(payload.events)}


@router.get("/news/historical")
def query_historical_news(
    start_utc: str = Query(...),
    end_utc: str = Query(...),
    symbol: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Query historical Tier-1 macro news events overlapping [start_utc, end_utc]."""
    import pandas as pd

    try:
        s_dt = pd.to_datetime(start_utc, utc=True).to_pydatetime()
        e_dt = pd.to_datetime(end_utc, utc=True).to_pydatetime()
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"start_utc and end_utc must be dates: {exc}")
    events = news_guard.load_historical_events(db, s_dt, e_dt, symbol=symbol)
    for ev in events:
        if isinstance(ev.get("event_time_utc"), datetime):
            ev["event_time_utc"] = ev["event_time_utc"].isoformat()
    return {"count": len(events), "events": events}
