"""REST Routes for Gemini Supervisory Brain, Live Scheduler & Macro News."""

from datetime import datetime, timedelta
from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.core.symbol_utils import resolve_broker_symbol
from backend.app.db.session import get_db
from backend.app.db.models import AppSettings, GeminiAnalysisReport, TradingPairBot, TradeLedger, LearnedPairRule, PairPatternMemory, SavedStrategy, StrategyScript
from backend.app.ai_brain.scheduler import scheduler
from backend.app.ai_brain.news_guard import news_guard
from backend.app.ai_brain.forensic_learner import forensic_learner
from backend.app.ai_brain.cache_manager import cache_manager
from backend.app.ai_brain.gemini_supervisor import gemini_supervisor, INSTITUTIONAL_SUPERVISOR_SYSTEM_PROMPT
from backend.app.mt5_bridge.connector import mt5_connector

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai", tags=["Gemini Supervisory Brain"])
brain_router = APIRouter(prefix="/ai-brain", tags=["Gemini Supervisory Brain (/ai-brain alias)"])


# Pydantic Schemas
class IntervalUpdateSchema(BaseModel):
    global_scan_interval_sec: Optional[int] = Field(None, ge=5, le=3600)
    pair_intervals: Optional[Dict[str, int]] = None


class NewsEventCreateSchema(BaseModel):
    event_time_utc: datetime
    currency: str = Field(..., max_length=8, description="USD, EUR, GBP, JPY")
    title: str = Field(..., description="Release title (e.g. US CPI YoY)")
    impact: str = Field("HIGH", description="HIGH, MEDIUM, LOW")
    forecast: Optional[str] = None
    previous: Optional[str] = None


@router.get("/reports")
def list_ai_reports(
    symbol: Optional[str] = None,
    account_type: Optional[str] = None,
    limit: int = Query(50, le=200),
    db: Session = Depends(get_db),
):
    """List historical Gemini Supervisory analysis reports and market thesis."""
    query = db.query(GeminiAnalysisReport)
    if symbol:
        resolved = resolve_broker_symbol(symbol, db)
        clean = resolved.rstrip("#")
        query = query.filter((GeminiAnalysisReport.symbol == resolved) | (GeminiAnalysisReport.symbol == clean) | (GeminiAnalysisReport.symbol == f"{clean}#"))
    if account_type:
        query = query.filter(GeminiAnalysisReport.account_type == account_type.upper())

    reports = query.order_by(GeminiAnalysisReport.scanned_at_utc.desc()).limit(limit).all()

    return [
        {
            "id": r.id,
            "account_type": r.account_type,
            "symbol": r.symbol,
            "market_regime": r.market_regime,
            "decision": r.decision,
            "recommended_mode": r.recommended_mode,
            "confidence": float(r.confidence),
            "entry_price": float(r.entry_price) if r.entry_price else None,
            "stop_loss": float(r.stop_loss) if r.stop_loss else None,
            "tp1": float(r.tp1) if r.tp1 else None,
            "tp2": float(r.tp2) if r.tp2 else None,
            "news_summary": r.news_summary,
            "thesis_text": r.thesis_text,
            "execution_status": r.execution_status,
            "readiness_pct": getattr(r, "readiness_pct", 0),
            "watch_bias": getattr(r, "watch_bias", "NONE"),
            "wait_gate": getattr(r, "wait_gate", None),
            "wait_gate_reason": getattr(r, "wait_gate_reason", None),
            "upcoming_setup": json.loads(r.upcoming_setup_json) if getattr(r, "upcoming_setup_json", None) else None,
            "scanned_at_utc": r.scanned_at_utc.isoformat(),
            "scanned_at_ist": to_ist_str(r.scanned_at_utc),
        }
        for r in reports
    ]


@router.get("/wait-reasons")
@brain_router.get("/wait-reasons")
def get_wait_reasons(
    hours: int = Query(24, ge=1, le=168),
    symbol: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Why Gemini is not trading: first failed 5-gate audit per non-EXECUTE scan over the last `hours`.

    Uses the stored `wait_gate` column, and falls back to the gate audit inside `raw_snapshot_json`
    for reports written before that column existed.
    """
    from collections import Counter

    from backend.app.ai_brain.gemini_supervisor import extract_wait_gate

    since = now_utc() - timedelta(hours=hours)
    q = db.query(GeminiAnalysisReport).filter(
        GeminiAnalysisReport.scanned_at_utc >= since,
        ~GeminiAnalysisReport.decision.like("EXECUTE%"),
        GeminiAnalysisReport.decision != "PLACE_LIMIT",
    )
    if symbol:
        q = q.filter(GeminiAnalysisReport.symbol == resolve_broker_symbol(symbol, db))
    by_gate: Counter = Counter()
    by_symbol: Dict[str, Counter] = {}
    examples: Dict[str, str] = {}
    decisions: Counter = Counter()
    for r in q.order_by(GeminiAnalysisReport.id.desc()).limit(5000).all():
        gate = getattr(r, "wait_gate", None)
        reason = getattr(r, "wait_gate_reason", None)
        if not gate:
            try:
                out = (json.loads(r.raw_snapshot_json or "{}") or {}).get("output") or {}
                gate, reason = extract_wait_gate(out.get("gate_audit"))
            except Exception:
                gate, reason = "NO_AUDIT", None
        by_gate[gate] += 1
        by_symbol.setdefault(r.symbol, Counter())[gate] += 1
        decisions[r.decision] += 1
        if reason and gate not in examples:
            examples[gate] = reason[:300]
    total = sum(by_gate.values())
    return {
        "hours": hours,
        "total_non_execute_scans": total,
        "decisions": dict(decisions),
        "by_gate": [
            {"gate": g, "count": n, "pct": round(n / total * 100.0, 1) if total else 0.0, "example": examples.get(g)}
            for g, n in by_gate.most_common()
        ],
        "by_symbol": {sym: dict(c.most_common()) for sym, c in sorted(by_symbol.items())},
    }


@router.get("/upcoming-setups")
@brain_router.get("/upcoming-setups")
@router.get("/radar")
@brain_router.get("/radar")
def get_upcoming_setups(db: Session = Depends(get_db)):
    """
    Return active upcoming setups across all pairs with live tick distance calculations.
    Splits into:
    1. actionable_setups: STAGE_PENDING / PLANNED trades ready for autonomous execution.
    2. watchlist_radar: Developing pre-trigger setups categorized into Scalp vs Swing.
    """
    st = db.query(AppSettings).filter_by(id=1).first()
    active_type = st.active_account_type if st else "DEMO"
    exec_mode = st.execution_mode if st else "AUTO"

    # 1. Actionable Setups (PLANNED in TradeLedger)
    planned_trades = (
        db.query(TradeLedger)
        .filter_by(account_type=active_type, status="PLANNED")
        .order_by(TradeLedger.opened_at_utc.desc())
        .all()
    )

    actionable = []
    for t in planned_trades:
        pair_bot = db.query(TradingPairBot).filter_by(symbol=t.symbol).first()
        digits = pair_bot.digits if pair_bot else 2
        max_spread_pts = pair_bot.max_spread_points if pair_bot else 35
        zone_pad = float(max_spread_pts) * (10 ** -digits) * 0.5

        cur_price = float(t.entry_price)
        dist_pts = 0
        in_zone = True

        if mt5_connector.is_connected:
            from backend.app.core.instruments import resolve_marketwatch_symbol
            from backend.app.mt5_bridge.mt5_actor import mt5_actor
            try:
                mw_sym = resolve_marketwatch_symbol(t.symbol)

                def _fetch_tick_staged():
                    import MetaTrader5 as mt5
                    return mt5.symbol_info_tick(mw_sym) or mt5.symbol_info_tick(t.symbol)

                tick = mt5_actor.execute_sync(_fetch_tick_staged)
                if tick:
                    cur_price = tick.ask if t.direction == "BUY" else tick.bid
                    if t.direction == "BUY":
                        dist_pts = int(round((cur_price - float(t.entry_price)) * (10 ** digits)))
                    else:
                        dist_pts = int(round((float(t.entry_price) - cur_price) * (10 ** digits)))
                    in_zone = abs(dist_pts) <= 10
            except Exception:
                pass

        entry_f = float(t.entry_price)
        sl_f = float(t.sl)
        tp1_f = float(t.tp1)
        tp2_f = float(t.tp2)
        sl_dist = abs(entry_f - sl_f)
        tp_dist = abs(tp2_f - entry_f)
        rr = round(tp_dist / max(0.0001, sl_dist), 2)

        actionable.append({
            "id": t.id,
            "trade_id": t.id,
            "symbol": t.symbol,
            "asset_class": getattr(pair_bot, "asset_class", "COMMODITIES") if pair_bot else "COMMODITIES",
            "direction": t.direction,
            "mode": t.mode,
            "setup_mode": t.mode,
            "trade_style": t.mode,
            "digits": digits,
            "lots": float(t.lots),
            "entry_price": entry_f,
            "planned_entry": entry_f,
            "trigger_price": entry_f,
            "trigger_zone_low": round(entry_f - zone_pad, digits),
            "trigger_zone_high": round(entry_f + zone_pad, digits),
            "sl": sl_f,
            "planned_sl": sl_f,
            "tp1": tp1_f,
            "planned_tp1": tp1_f,
            "tp2": tp2_f,
            "planned_tp2": tp2_f,
            "rr_ratio": rr,
            "projected_rr": rr,
            "current_price": cur_price,
            "distance_points": dist_pts,
            "distance_pips_or_pct": round(abs(cur_price - entry_f), digits),
            "in_trigger_zone": in_zone,
            "status": "READY_TO_EXECUTE" if in_zone else ("APPROACHING" if abs(dist_pts) <= 25 else "DEVELOPING"),
            "readiness_pct": 95 if in_zone else 80,
            "proximity_pct": 95 if in_zone else max(10, 90 - abs(dist_pts)),
            "thesis": t.ai_analysis_summary,
            "staged_at_ist": to_ist_str(t.opened_at_utc),
        })

    from backend.app.core.instruments import check_session_compatibility

    # 2. Watchlist Radar (Latest Gemini Analysis Reports with upcoming setups)
    pairs = db.query(TradingPairBot).filter_by(enabled=True).all()
    watchlist = []

    for p in pairs:
        if check_session_compatibility(p.symbol).get("disabled"):
            continue  # its last report is stale: the pair is never scanned or traded
        latest_rep = (
            db.query(GeminiAnalysisReport)
            .filter_by(account_type=active_type, symbol=p.symbol)
            .order_by(GeminiAnalysisReport.scanned_at_utc.desc())
            .first()
        )
        if not latest_rep:
            continue

        upcoming_data = None
        if getattr(latest_rep, "upcoming_setup_json", None):
            try:
                upcoming_data = json.loads(latest_rep.upcoming_setup_json)
            except Exception:
                pass

        if not upcoming_data:
            entry_p = float(latest_rep.entry_price or 0.0)
            sl_p = float(latest_rep.stop_loss or 0.0)
            tp1_p = float(latest_rep.tp1 or 0.0)
            tp2_p = float(latest_rep.tp2 or 0.0)
            if entry_p > 0 and sl_p > 0:
                is_buy = entry_p > sl_p
                style = latest_rep.recommended_mode if latest_rep.recommended_mode in ("SCALP", "SWING") else "SCALP"
                upcoming_data = {
                    "watch_bias": "BULLISH_WATCH" if is_buy else "BEARISH_WATCH",
                    "setup_mode": style,
                    "trade_style": style,
                    "asset_class": p.asset_class,
                    "planning_tf": "M15" if style == "SCALP" else "H4",
                    "execution_tf": "M5" if style == "SCALP" else "H1",
                    "trigger_zone_low": round(entry_p - (float(p.max_spread_points) * (10 ** -p.digits)), p.digits),
                    "trigger_zone_high": round(entry_p + (float(p.max_spread_points) * (10 ** -p.digits)), p.digits),
                    "trigger_price": entry_p,
                    "planned_entry": entry_p,
                    "planned_sl": sl_p,
                    "planned_tp1": tp1_p,
                    "planned_tp2": tp2_p,
                    "rr_ratio": round(abs(tp2_p - entry_p) / max(0.0001, abs(entry_p - sl_p)), 2),
                    "projected_rr": round(abs(tp2_p - entry_p) / max(0.0001, abs(entry_p - sl_p)), 2),
                    "readiness_pct": 70,
                    "trigger_condition": f"Supervisory {latest_rep.decision} confirmation",
                    "invalidation_level": sl_p,
                    "invalidation_price": sl_p,
                    "expected_window": "Next 1-3 hours",
                    "expires_at": (now_utc() + timedelta(hours=2 if style == "SCALP" else 24)).isoformat(),
                }

        if upcoming_data and upcoming_data.get("planned_entry"):
            p_entry = float(upcoming_data["planned_entry"])
            bias = upcoming_data.get("watch_bias", "NONE")
            z_low = float(upcoming_data.get("trigger_zone_low") or (p_entry * 0.999))
            z_high = float(upcoming_data.get("trigger_zone_high") or (p_entry * 1.001))
            t_price = float(upcoming_data.get("trigger_price") or p_entry)
            style = upcoming_data.get("trade_style") or upcoming_data.get("setup_mode") or "SCALP"
            p_tf = upcoming_data.get("planning_tf") or ("M15" if style == "SCALP" else "H4")
            e_tf = upcoming_data.get("execution_tf") or ("M5" if style == "SCALP" else "H1")
            inv_p = float(upcoming_data.get("invalidation_price") or upcoming_data.get("invalidation_level") or (upcoming_data.get("planned_sl") or 0.0))
            exp_at = upcoming_data.get("expires_at") or (now_utc() + timedelta(hours=2 if style == "SCALP" else 24)).isoformat()

            cur_price = p_entry
            dist_pts = 0
            if mt5_connector.is_connected:
                from backend.app.mt5_bridge.mt5_actor import mt5_actor
                try:
                    def _fetch_tick_upcoming():
                        import MetaTrader5 as mt5
                        return mt5.symbol_info_tick(p.symbol)

                    tick = mt5_actor.execute_sync(_fetch_tick_upcoming)
                    if tick:
                        cur_price = tick.ask if "BULL" in bias else tick.bid
                        if "BULL" in bias:
                            dist_pts = int(round((cur_price - p_entry) * (10 ** p.digits)))
                        else:
                            dist_pts = int(round((p_entry - cur_price) * (10 ** p.digits)))
                except Exception:
                    pass

            in_zone = z_low <= cur_price <= z_high
            status_tag = "TRIGGER_READY" if (in_zone or abs(dist_pts) <= 5) else ("APPROACHING" if abs(dist_pts) <= 25 else "DEVELOPING")

            # Calculate proximity percentage 0-100%
            sl_p = float(upcoming_data.get("planned_sl") or 0.0)
            spread_impact = round((float(p.max_spread_points) * (10 ** -p.digits) / max(0.0001, abs(p_entry - sl_p))) * 100, 1) if sl_p > 0 else 5.0

            proximity = int(max(0, min(100, 100 - (abs(dist_pts) * 2)))) if in_zone else max(10, min(95, 100 - abs(dist_pts)))

            sess_info = check_session_compatibility(p.symbol, mode=style)

            watchlist.append({
                "symbol": p.symbol,
                "asset_class": p.asset_class,
                "trade_style": style.upper(),
                "setup_mode": style.upper(),
                "session_allowed": sess_info.get("allowed", True),
                "session_status_label": sess_info.get("status_label", "SESSION ACTIVE"),
                "session_reason": sess_info.get("reason", "OK"),
                "planning_tf": p_tf,
                "execution_tf": e_tf,
                "trigger_price": t_price,
                "distance_pips_or_pct": round(abs(cur_price - p_entry), p.digits),
                "invalidation_price": inv_p,
                "projected_rr": float(upcoming_data.get("projected_rr") or upcoming_data.get("rr_ratio") or 2.5),
                "expires_at": exp_at,
                "proximity_pct": proximity,
                "spread_impact_pct": spread_impact,
                "report_id": latest_rep.id,
                "market_regime": latest_rep.market_regime,
                "decision": latest_rep.decision,
                "confidence": float(latest_rep.confidence),
                "watch_bias": bias,
                "trigger_zone_low": z_low,
                "trigger_zone_high": z_high,
                "planned_entry": p_entry,
                "planned_sl": sl_p,
                "planned_tp1": float(upcoming_data.get("planned_tp1") or 0.0),
                "planned_tp2": float(upcoming_data.get("planned_tp2") or 0.0),
                "rr_ratio": float(upcoming_data.get("rr_ratio") or 2.5),
                "readiness_pct": int(upcoming_data.get("readiness_pct") or 65),
                "trigger_condition": upcoming_data.get("trigger_condition", ""),
                "invalidation_level": inv_p,
                "expected_window": upcoming_data.get("expected_window", ""),
                "current_price": cur_price,
                "distance_points": dist_pts,
                "in_trigger_zone": in_zone,
                "status": status_tag,
                "thesis": latest_rep.thesis_text,
                "scanned_at_ist": to_ist_str(latest_rep.scanned_at_utc),
            })

    scalp_setups = [item for item in watchlist if item.get("trade_style") == "SCALP"]
    swing_setups = [item for item in watchlist if item.get("trade_style") == "SWING"]

    return {
        "status": "SUCCESS",
        "account_type": active_type,
        "execution_mode": exec_mode,
        "actionable_setups": actionable,
        "watchlist_radar": watchlist,
        "scalp_setups": scalp_setups,
        "swing_setups": swing_setups,
        "total_actionable": len(actionable),
        "total_watchlist": len(watchlist),
        "total_scalp": len(scalp_setups),
        "total_swing": len(swing_setups),
    }


@router.post("/scan/{symbol}")
async def trigger_manual_scan(symbol: str, db: Session = Depends(get_db)):
    """Trigger an immediate supervisory scan for a specific pair, bypassing countdown timer."""
    resolved = resolve_broker_symbol(symbol, db)
    report = await scheduler.execute_pair_scan(resolved, db=db, bypass_circuit_breaker=True)
    if not report:
        raise HTTPException(
            status_code=404,
            detail=f"Pair '{resolved}' could not be scanned or was not found in database.",
        )

    return {
        "status": "SCANNED",
        "symbol": report.symbol,
        "market_regime": report.market_regime,
        "decision": report.decision,
        "recommended_mode": report.recommended_mode,
        "confidence": float(report.confidence),
        "execution_status": report.execution_status,
        "thesis_text": report.thesis_text,
        "scanned_at_ist": to_ist_str(report.scanned_at_utc),
    }


@router.post("/scan-all")
async def trigger_scan_all(db: Session = Depends(get_db)):
    """Trigger immediate supervisory analysis across all enabled trading pairs."""
    pairs = db.query(TradingPairBot).filter_by(enabled=True).all()
    results = []

    for p in pairs:
        rep = await scheduler.execute_pair_scan(p.symbol, db=db, bypass_circuit_breaker=True)
        if rep:
            results.append({
                "symbol": rep.symbol,
                "regime": rep.market_regime,
                "decision": rep.decision,
                "status": rep.execution_status,
            })

    return {
        "status": "COMPLETED",
        "scanned_count": len(results),
        "results": results,
    }


@router.post("/interval")
def update_intervals(payload: IntervalUpdateSchema):
    """Update global or per-pair scan intervals in MySQL and reset timers immediately."""
    scheduler.update_intervals(
        global_interval_sec=payload.global_scan_interval_sec,
        pair_intervals=payload.pair_intervals,
    )
    return {
        "status": "SUCCESS",
        "message": "Scan intervals updated and countdown timers reset.",
        "global_scan_interval_sec": payload.global_scan_interval_sec,
        "pair_intervals": payload.pair_intervals,
    }


class CopilotStageSchema(BaseModel):
    symbol: str
    mode: str = "SCALP"
    direction: str = "BUY"
    entry_price: float
    sl: float
    tp1: float
    tp2: float
    lots: Optional[float] = None
    ai_analysis_summary: Optional[str] = None


@router.post("/copilot/stage")
def stage_copilot_trade(payload: CopilotStageSchema, db: Session = Depends(get_db)):
    """Stage a planned trade setup into TradeLedger for 1-click execution."""
    st = db.query(AppSettings).filter_by(id=1).first()
    active_type = st.active_account_type if st else "DEMO"
    resolved = resolve_broker_symbol(payload.symbol, db)

    lots = payload.lots or 0.01
    trade = TradeLedger(
        account_type=active_type,
        position_id=0,
        symbol=resolved,
        magic_number=1001 if payload.mode.upper() == "SCALP" else 2001,
        mode=payload.mode.upper(),
        direction=payload.direction.upper(),
        lots=Decimal(str(lots)),
        initial_lots=Decimal(str(lots)),
        entry_price=Decimal(str(payload.entry_price)),
        sl=Decimal(str(payload.sl)),
        initial_sl=Decimal(str(payload.sl)),
        tp1=Decimal(str(payload.tp1)),
        tp2=Decimal(str(payload.tp2)),
        status="PLANNED",
        ai_analysis_summary=payload.ai_analysis_summary or "Staged from Gemini Supervisory Feed",
        opened_at_utc=now_utc(),
    )
    db.add(trade)
    db.commit()
    db.refresh(trade)
    return {
        "status": "STAGED",
        "trade_id": trade.id,
        "symbol": trade.symbol,
        "direction": trade.direction,
        "mode": trade.mode,
        "entry_price": float(trade.entry_price),
        "sl": float(trade.sl),
        "tp1": float(trade.tp1),
        "tp2": float(trade.tp2),
        "lots": float(trade.lots),
    }


@router.post("/copilot/{trade_id}/approve")
async def approve_copilot_trade(trade_id: int):
    """1-click user execution of a staged PLANNED Copilot trade setup."""
    try:
        ok, msg = await scheduler.approve_copilot_setup(trade_id)
        if not ok:
            raise HTTPException(status_code=400, detail={"error": "APPROVAL_FAILED", "message": msg})
        return {"status": "EXECUTED", "message": msg}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error approving copilot trade #{trade_id}: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail={"error": "EXECUTION_ERROR", "message": str(e)})


@router.post("/copilot/{trade_id}/reject")
async def reject_copilot_trade(trade_id: int):
    """1-click dismissal of a staged PLANNED Copilot trade setup."""
    try:
        ok, msg = await scheduler.reject_copilot_setup(trade_id)
        if not ok:
            raise HTTPException(status_code=400, detail={"error": "REJECTION_FAILED", "message": msg})
        return {"status": "DISMISSED", "message": msg}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error rejecting copilot trade #{trade_id}: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail={"error": "REJECTION_ERROR", "message": str(e)})


@router.get("/news")
def get_macro_news_and_blackouts(symbol: Optional[str] = None, db: Session = Depends(get_db)):
    """View active Tier-1 macro economic calendar events and current blackout status."""
    events = news_guard.load_events_from_db(db=db)

    blackout_info = None
    if symbol:
        resolved = resolve_broker_symbol(symbol, db)
        blackout_res = news_guard.check_blackout(resolved)
        blackout_info = blackout_res.to_dict()

    return {
        "total_events": len(events),
        "events": [
            {
                "id": ev["id"],
                "currency": ev["currency"],
                "title": ev["title"],
                "impact": ev["impact"],
                "forecast": ev.get("forecast"),
                "previous": ev.get("previous"),
                "event_time_utc": ev["event_time_utc"].isoformat(),
                "event_time_ist": to_ist_str(ev["event_time_utc"]),
            }
            for ev in events
        ],
        "blackout_check": blackout_info,
    }


@router.post("/news")
def create_macro_news_event(payload: NewsEventCreateSchema, db: Session = Depends(get_db)):
    """Add a Tier-1 macro news event to the economic calendar."""
    ev = news_guard.add_event(
        event_time_utc=payload.event_time_utc,
        currency=payload.currency,
        title=payload.title,
        impact=payload.impact,
        forecast=payload.forecast,
        previous=payload.previous,
        db=db,
    )
    return {
        "status": "CREATED",
        "event": {
            "id": ev["id"],
            "currency": ev["currency"],
            "title": ev["title"],
            "impact": ev["impact"],
            "event_time_utc": ev["event_time_utc"].isoformat(),
            "event_time_ist": to_ist_str(ev["event_time_utc"]),
        },
    }


class RuleStatusSchema(BaseModel):
    status: str = Field(..., description="LIVE, CANDIDATE, LOCKED, RETIRED, DEPRECATED")


def _serialize_rules(rules: List[LearnedPairRule]) -> List[dict]:
    res = []
    for r in rules:
        cond = json.loads(r.condition_json) if r.condition_json else {}
        act = json.loads(r.action_json) if r.action_json else {}
        origin_ids = json.loads(r.origin_loss_ids_json) if r.origin_loss_ids_json else []
        reason = act.get("reason") or cond.get("reason") or f"Blocks trade setups on {r.symbol} matching previous stop-loss fingerprint."
        category = "NEWS" if "NEWS" in r.rule_code else ("LIQU" if "LIQU" in r.rule_code else ("COUN" if "COUN" in r.rule_code else "REGI"))
        res.append({
            "id": r.id,
            "rule_code": r.rule_code,
            "symbol": r.symbol,
            "mode": r.mode,
            "status": r.status,
            "condition": cond,
            "action": act,
            "failure_reason": reason,
            "rule_description": reason,
            "category": category,
            "origin_loss_ids": origin_ids,
            "backtest_net_improvement_pct": float(r.backtest_net_improvement_pct or 0.0),
            "profit_factor_before": float(getattr(r, "profit_factor_before", 0.0) or 0.0),
            "profit_factor_after": float(getattr(r, "profit_factor_after", 0.0) or 0.0),
            "shadow_pf_before": float(getattr(r, "profit_factor_before", 0.0) or 0.0),
            "shadow_pf_after": float(getattr(r, "profit_factor_after", 0.0) or 0.0),
            "net_r_delta": float(getattr(r, "net_r_delta", 0.0) or 0.0),
            "net_r_saved": float(getattr(r, "net_r_delta", 0.0) or 0.0),
            "winners_preserved_pct": float(getattr(r, "winners_preserved_pct", 100.0) or 100.0),
            "winners_kept_pct": float(getattr(r, "winners_preserved_pct", 100.0) or 100.0),
            "avoided_losses_usd": float(getattr(r, "avoided_losses_usd", 0.0) or 0.0),
            "loss_avoided_usd": float(getattr(r, "avoided_losses_usd", 0.0) or 0.0),
            "trigger_count": int(getattr(r, "trigger_count", 0) or 0),
            "recent_profit_factor": float(getattr(r, "recent_profit_factor", 0.0) or 0.0),
            "shadow_scorecard": json.loads(r.shadow_scorecard_json) if getattr(r, "shadow_scorecard_json", None) else None,
            "created_at": r.created_at_utc.isoformat() if r.created_at_utc else "",
            "created_at_utc": r.created_at_utc.isoformat() if r.created_at_utc else "",
            "created_at_ist": to_ist_str(r.created_at_utc) if r.created_at_utc else "",
        })
    return res


@router.get("/rules")
def list_learned_rules(
    symbol: Optional[str] = None,
    status: Optional[str] = None,
    mode: Optional[str] = None,
    as_dict: bool = False,
    db: Session = Depends(get_db),
):
    """List self-learned JSON filter rules produced by post-mortem forensics."""
    query = db.query(LearnedPairRule)
    if symbol:
        resolved = resolve_broker_symbol(symbol, db)
        clean = resolved.rstrip("#")
        query = query.filter(
            (LearnedPairRule.symbol == resolved)
            | (LearnedPairRule.symbol == clean)
            | (LearnedPairRule.symbol == f"{clean}#")
        )
    if status:
        query = query.filter_by(status=status.upper())
    if mode:
        query = query.filter_by(mode=mode.upper())

    rules = query.order_by(LearnedPairRule.created_at_utc.desc()).all()
    res = _serialize_rules(rules)
    if as_dict:
        return {
            "rules": res,
            "live_count": sum(1 for r in res if r["status"] == "LIVE"),
            "locked_count": sum(1 for r in res if r["status"] == "LOCKED"),
            "candidate_count": sum(1 for r in res if r["status"] == "CANDIDATE"),
            "retired_count": sum(1 for r in res if r["status"] in ("RETIRED", "DEPRECATED")),
            "deprecated_count": sum(1 for r in res if r["status"] == "DEPRECATED"),
            "total_count": len(res),
        }
    return res


@brain_router.get("/rules")
def list_learned_rules_vault(
    symbol: Optional[str] = None,
    status: Optional[str] = None,
    mode: Optional[str] = None,
    as_list: bool = False,
    db: Session = Depends(get_db),
):
    """Vault endpoint returning serialized rules + live aggregate status counters."""
    query = db.query(LearnedPairRule)
    if symbol:
        resolved = resolve_broker_symbol(symbol, db)
        clean = resolved.rstrip("#")
        query = query.filter(
            (LearnedPairRule.symbol == resolved)
            | (LearnedPairRule.symbol == clean)
            | (LearnedPairRule.symbol == f"{clean}#")
        )
    if status:
        query = query.filter_by(status=status.upper())
    if mode:
        query = query.filter_by(mode=mode.upper())

    rules = query.order_by(LearnedPairRule.created_at_utc.desc()).all()
    res = _serialize_rules(rules)
    if as_list:
        return res
    return {
        "rules": res,
        "live_count": sum(1 for r in res if r["status"] == "LIVE"),
        "locked_count": sum(1 for r in res if r["status"] == "LOCKED"),
        "candidate_count": sum(1 for r in res if r["status"] == "CANDIDATE"),
        "retired_count": sum(1 for r in res if r["status"] in ("RETIRED", "DEPRECATED")),
        "deprecated_count": sum(1 for r in res if r["status"] == "DEPRECATED"),
        "total_count": len(res),
    }


@router.post("/rules/{rule_id}/status")
@brain_router.post("/rules/{rule_id}/status")
def update_rule_status(
    rule_id: int,
    payload: RuleStatusSchema,
    db: Session = Depends(get_db),
):
    """Thin alias delegating to the single canonical write path `/api/learning/rules/{rule_id}/status`."""
    from backend.app.api.routes.learning import (
        RuleStatusUpdateSchema,
        update_rule_lifecycle_status,
    )

    return update_rule_lifecycle_status(
        rule_id=rule_id,
        payload=RuleStatusUpdateSchema(status=payload.status),
        db=db,
    )


@router.delete("/rules/{rule_id}")
@brain_router.delete("/rules/{rule_id}")
def delete_learned_rule(rule_id: int, db: Session = Depends(get_db)):
    """Permanently delete/remove a self-learned rule from the vault."""
    rule = db.query(LearnedPairRule).filter_by(id=rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail=f"LearnedPairRule #{rule_id} not found")
    code = rule.rule_code
    db.delete(rule)
    db.commit()
    return {
        "status": "SUCCESS",
        "rule_id": rule_id,
        "rule_code": code,
        "message": f"Rule {code} permanently removed from vault.",
    }


@router.post("/circuit-breaker/reset")
@brain_router.post("/circuit-breaker/reset")
def reset_circuit_breaker(db: Session = Depends(get_db)):
    """Manually reset and clear the Daily Drawdown Circuit Breaker to resume autonomous trading."""
    prev_reason = scheduler.circuit_breaker_reason
    scheduler.circuit_breaker_tripped = False
    scheduler.circuit_breaker_until_utc = None
    scheduler.circuit_breaker_reason = None
    scheduler.circuit_breaker_code = None
    scheduler._record_circuit_breaker_event(
        db,
        title="Circuit Breaker Reset (manual)",
        severity="INFO",
        details={"note": "Manual reset from UI/API", "previous_reason": prev_reason},
    )

    try:
        import asyncio
        from backend.app.ai_brain.telegram_notifier import telegram_notifier
        loop = asyncio.get_running_loop()
        loop.create_task(
            telegram_notifier.notify_system_guardrail(
                alert_type="CIRCUIT_BREAKER_RESET",
                title="Circuit Breaker Manually Cleared",
                details=f"Trader manually reset circuit breaker. Previous halt reason: {prev_reason or 'Daily Limit'}. Autonomous scanning and execution resumed.",
                action_taken="Scanning and Execution Unpaused",
                severity="INFO",
            )
        )
    except Exception as te:
        logger.debug(f"Circuit breaker reset notification note: {te}")

    return {
        "status": "SUCCESS",
        "message": "Circuit Breaker manually reset. Autonomous trade scanning and execution active.",
        "guardrail_status": scheduler.get_guardrail_status(db),
    }


@router.get("/attribution")
@brain_router.get("/attribution")
def get_epoch_attribution(
    account_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Return epoch-scoped post-trade attribution grouped by (symbol, mode, session, exit_reason)."""
    st = db.query(AppSettings).filter_by(id=1).first()
    active_type = (account_type or (st.active_account_type if st else "DEMO")).upper()
    return forensic_learner.compute_epoch_attribution(db=db, account_type=active_type)


@router.post("/attribution/apply-suggestions")
@brain_router.post("/attribution/apply-suggestions")
def apply_epoch_attribution_suggestions(
    account_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Convert negative-expectancy epoch attribution findings into CANDIDATE/LIVE rules via shadow validation."""
    st = db.query(AppSettings).filter_by(id=1).first()
    active_type = (account_type or (st.active_account_type if st else "DEMO")).upper()
    return forensic_learner.apply_epoch_attribution_suggestions(db=db, account_type=active_type)


@router.post("/forensics/{trade_id}")
def trigger_manual_forensics(trade_id: int, db: Session = Depends(get_db)):
    """Manually execute post-mortem diagnostics on a closed trade."""
    trade = db.query(TradeLedger).filter_by(id=trade_id).first()
    if not trade:
        raise HTTPException(status_code=404, detail=f"Trade #{trade_id} not found in TradeLedger")

    rule = forensic_learner.run_sl_hit_postmortem(trade_id, db)
    return {
        "status": "COMPLETED",
        "trade_id": trade_id,
        "loss_postmortem_text": trade.loss_postmortem_text,
        "generated_rule": {
            "id": rule.id,
            "rule_code": rule.rule_code,
            "status": rule.status,
            "improvement_pct": float(rule.backtest_net_improvement_pct),
        } if rule else None,
    }


@router.get("/pattern-memory")
def get_pattern_memory(
    symbol: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """
    Fetch per-pair pattern win/loss memory scorecard (strictly isolating GOLD# vs BTCUSD#).
    """
    query = db.query(PairPatternMemory)
    if symbol:
        resolved = resolve_broker_symbol(symbol, db)
        clean = resolved.rstrip("#")
        query = query.filter(
            (PairPatternMemory.symbol == resolved)
            | (PairPatternMemory.symbol == clean)
            | (PairPatternMemory.symbol == f"{clean}#")
        )

    records = query.order_by(PairPatternMemory.symbol.asc(), PairPatternMemory.win_rate_pct.desc()).all()
    return [
        {
            "id": r.id,
            "symbol": r.symbol,
            "mode": r.mode,
            "pattern_signature": r.pattern_signature,
            "session_tag": r.session_tag,
            "wins": r.wins,
            "losses": r.losses,
            "total_trades": r.wins + r.losses,
            "win_rate_pct": float(r.win_rate_pct),
            "avg_r_multiple": float(r.avg_r_multiple),
            "net_pnl_usd": float(r.net_pnl_usd),
            "status": r.status,
            "last_ai_lesson": r.last_ai_lesson,
            "updated_at_ist": to_ist_str(r.updated_at),
        }
        for r in records
    ]


@router.get("/pending-limits")
async def get_pending_limits(db: Session = Depends(get_db)):
    """
    Return all active resting pending limit orders from MT5 broker terminal
    supplemented with TradeLedger records.
    """
    mt5_orders = []
    if mt5_connector.is_connected:
        try:
            mt5_orders = await mt5_connector.get_pending_orders()
        except Exception as e:
            logger.debug(f"Error fetching pending orders from MT5: {e}")

    # Also check TradeLedger for pending limits
    db_pending = db.query(TradeLedger).filter(TradeLedger.status == "PENDING").all()
    db_dict = {t.order_ticket: t for t in db_pending if t.order_ticket}

    combined = []
    seen_tickets = set()

    for ord_item in mt5_orders:
        t_id = ord_item.get("ticket")
        seen_tickets.add(t_id)
        db_rec = db_dict.get(t_id)
        combined.append({
            "ticket": t_id,
            "symbol": ord_item.get("symbol"),
            "order_type": ord_item.get("type") or ord_item.get("type_desc", "LIMIT"),
            "volume": ord_item.get("volume", 0.01),
            "price_open": ord_item.get("price_open", 0.0),
            "sl": ord_item.get("sl", 0.0),
            "tp": ord_item.get("tp", 0.0),
            "magic": ord_item.get("magic", 1001),
            "comment": ord_item.get("comment", ""),
            "state": "RESTING_ON_BROKER",
            "detected_patterns": json.loads(db_rec.detected_patterns_json) if db_rec and db_rec.detected_patterns_json else [],
        })

    for t in db_pending:
        if t.order_ticket not in seen_tickets:
            combined.append({
                "ticket": t.order_ticket or t.id,
                "symbol": t.symbol,
                "order_type": f"{t.direction}_LIMIT",
                "volume": float(t.lots),
                "price_open": float(t.entry_price),
                "sl": float(t.sl),
                "tp": float(t.tp2),
                "magic": t.magic_number,
                "comment": f"AUTO_{t.mode}",
                "state": "PENDING_EXECUTION",
                "detected_patterns": json.loads(t.detected_patterns_json) if t.detected_patterns_json else [],
            })

    return combined


# ============================================================================
# TASK 2: Daily Automated Cache Hygiene Engine Endpoints
# ============================================================================

class CacheConfigSchema(BaseModel):
    auto_daily_enabled: Optional[bool] = None
    daily_purge_hour_utc: Optional[int] = Field(None, ge=0, le=23)


@router.get("/cache/status")
def get_cache_status(db: Session = Depends(get_db)):
    """Return cache hygiene metrics, counts, last cleared, and next scheduled purge."""
    return cache_manager.get_status(db=db)


@router.post("/cache/clear")
def clear_cache_now(force_all: bool = False, db: Session = Depends(get_db)):
    """Trigger immediate manual cache purge for memory DFs, expired radar items, and payload buffers."""
    summary = cache_manager.purge_stale_entries(force_all=force_all, reason="USER_MANUAL_PURGE", db=db)
    status = cache_manager.get_status(db=db)
    return {
        "status": "SUCCESS",
        "message": f"Cache cleared: {summary['items_cleared']} items purged, ~{summary['estimated_bytes_freed']} bytes freed.",
        "summary": summary,
        "current_status": status,
    }


@router.patch("/cache/config")
def update_cache_config(payload: CacheConfigSchema, db: Session = Depends(get_db)):
    """Update auto-daily cache purge settings."""
    updated = cache_manager.configure(
        auto_daily_enabled=payload.auto_daily_enabled,
        daily_purge_hour_utc=payload.daily_purge_hour_utc,
        db=db,
    )
    return {"status": "SUCCESS", "config": updated}


# Endpoints attached to brain_router (/api/ai-brain/*)

@brain_router.get("/cache/status")
def get_cache_status_alias(db: Session = Depends(get_db)):
    return get_cache_status(db=db)

@brain_router.post("/cache/clear")
def clear_cache_now_alias(force_all: bool = False, db: Session = Depends(get_db)):
    return clear_cache_now(force_all=force_all, db=db)

@brain_router.patch("/cache/config")
def update_cache_config_alias(payload: CacheConfigSchema, db: Session = Depends(get_db)):
    return update_cache_config(payload=payload, db=db)


# ============================================================================
# TASK 4: Dynamic AI Scanning Interval & Timeframe Planning Controls
# ============================================================================

class ScannerConfigSchema(BaseModel):
    global_scan_interval_sec: Optional[int] = Field(None, ge=5, le=3600)
    scalp_planning_tf: Optional[str] = None
    scalp_execution_tf: Optional[str] = None
    swing_planning_tf: Optional[str] = None
    swing_execution_tf: Optional[str] = None
    pair_enabled_map: Optional[Dict[str, bool]] = None
    pair_configs: Optional[Dict[str, Dict[str, Any]]] = None


def pair_scan_state(p: TradingPairBot) -> Dict[str, Any]:
    """Whether the main scan can ever look at this pair, and the plain reason when it cannot."""
    from backend.app.core.instruments import check_session_compatibility

    reason = None
    if not p.enabled:
        reason = "Switched off"
    elif not p.scalp_enabled and not p.swing_enabled:
        reason = "Scalp and swing are both switched off"
    elif all(check_session_compatibility(p.symbol, mode=m).get("disabled") for m in ("SCALP", "SWING")):
        reason = "Turned off by a fixed trading rule"
    return {"can_scan": reason is None, "scan_note": reason}


@router.get("/scanner/config")
def get_scanner_config(db: Session = Depends(get_db)):
    """Get active dynamic scanning intervals, timeframe matrix, and active pairs."""
    st = db.query(AppSettings).filter_by(id=1).first()
    pairs = db.query(TradingPairBot).all()
    return {
        "global_scan_interval_sec": st.global_scan_interval_sec if st else 300,
        "scalp_planning_tf": getattr(st, "scalp_planning_tf", "M15"),
        "scalp_execution_tf": getattr(st, "scalp_execution_tf", "M5"),
        "swing_planning_tf": getattr(st, "swing_planning_tf", "H4"),
        "swing_execution_tf": getattr(st, "swing_execution_tf", "H1"),
        "pairs": [
            {
                "symbol": p.symbol,
                "asset_class": p.asset_class,
                "enabled": p.enabled,
                "scalp_enabled": p.scalp_enabled,
                "swing_enabled": p.swing_enabled,
                **pair_scan_state(p),
                "scan_interval_sec": p.scan_interval_sec,
                "max_spread_points": p.max_spread_points,
            }
            for p in pairs
        ],
    }


@router.post("/scanner/config")
@router.patch("/scanner/config")
def update_scanner_config(payload: ScannerConfigSchema, db: Session = Depends(get_db)):
    """Hot-reload scanner intervals, timeframe matrix, and pair toggles without restart."""
    st = db.query(AppSettings).filter_by(id=1).first()
    if st:
        if payload.global_scan_interval_sec is not None:
            st.global_scan_interval_sec = payload.global_scan_interval_sec
        if payload.scalp_planning_tf is not None:
            st.scalp_planning_tf = payload.scalp_planning_tf
        if payload.scalp_execution_tf is not None:
            st.scalp_execution_tf = payload.scalp_execution_tf
        if payload.swing_planning_tf is not None:
            st.swing_planning_tf = payload.swing_planning_tf
        if payload.swing_execution_tf is not None:
            st.swing_execution_tf = payload.swing_execution_tf

    if payload.pair_enabled_map:
        for sym, is_en in payload.pair_enabled_map.items():
            resolved_sym = resolve_broker_symbol(sym, db)
            pb = db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == resolved_sym) | (TradingPairBot.symbol == sym) | (TradingPairBot.symbol == f"{sym}#")
            ).first()
            if pb:
                pb.enabled = is_en

    if payload.pair_configs:
        for sym, cfg in payload.pair_configs.items():
            if not isinstance(cfg, dict):
                continue
            resolved_sym = resolve_broker_symbol(sym, db)
            pb = db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == resolved_sym) | (TradingPairBot.symbol == sym) | (TradingPairBot.symbol == f"{sym}#")
            ).first()
            if pb:
                if "enabled" in cfg and cfg["enabled"] is not None:
                    pb.enabled = bool(cfg["enabled"])
                if "max_spread_points" in cfg and cfg["max_spread_points"] is not None:
                    pb.max_spread_points = int(cfg["max_spread_points"])
                if "scalp_enabled" in cfg and cfg["scalp_enabled"] is not None:
                    pb.scalp_enabled = bool(cfg["scalp_enabled"])
                if "swing_enabled" in cfg and cfg["swing_enabled"] is not None:
                    pb.swing_enabled = bool(cfg["swing_enabled"])

    db.commit()

    # Trigger hot-reload in scheduler
    try:
        scheduler._sync_pair_schedules(db)
    except Exception as e:
        logger.debug(f"Scheduler hot-reload note: {e}")

    return {"status": "SUCCESS", "message": "Scanner and timeframe configuration updated successfully."}


@router.get("/prompt-preview")
def get_prompt_preview(symbol: str = "GOLD#", db: Session = Depends(get_db)):
    """Render the exact institutional supervisor prompt for UI preview, plus daily per-model token usage."""
    from backend.app.ai_brain.usage_tracker import get_daily_llm_usage

    resolved = resolve_broker_symbol(symbol, db)
    rendered = gemini_supervisor.get_rendered_supervisor_prompt(resolved, db=db)
    daily_usage = get_daily_llm_usage(db=db)
    return {
        "status": "SUCCESS",
        "symbol": resolved,
        "prompt_template": INSTITUTIONAL_SUPERVISOR_SYSTEM_PROMPT,
        "rendered_prompt": rendered,
        "daily_tokens_by_model": daily_usage.get("by_model", {}),
        "daily_token_usage": {
            "date_utc": daily_usage.get("date_utc"),
            "total_tokens": daily_usage.get("total_tokens", 0),
            "radar_tokens_today": daily_usage.get("radar_tokens_today", 0),
            "radar_daily_token_budget": daily_usage.get("radar_daily_token_budget", 1500000),
            "screen_model": daily_usage.get("screen_model"),
            "screen_tokens_today": daily_usage.get("screen_tokens_today", 0),
            "screen_daily_token_budget": daily_usage.get("screen_daily_token_budget", 500000),
            "decision_model": daily_usage.get("decision_model"),
            "decision_tokens_today": daily_usage.get("decision_tokens_today", 0),
            "decision_daily_token_budget": daily_usage.get("decision_daily_token_budget", 1000000),
        },
    }


@router.post("/pairs/{symbol}/toggle")
def toggle_pair_enabled(symbol: str, db: Session = Depends(get_db)):
    """Toggle scanner enablement for a specific pair."""
    resolved = resolve_broker_symbol(symbol, db)
    pb = db.query(TradingPairBot).filter(
        (TradingPairBot.symbol == resolved) | (TradingPairBot.symbol == f"{resolved}#")
    ).first()
    if not pb:
        raise HTTPException(status_code=404, detail=f"Pair '{resolved}' not found.")
    pb.enabled = not pb.enabled
    db.commit()

    # Hot reload
    try:
        scheduler._sync_pair_schedules(db)
    except Exception:
        pass

    return {
        "status": "SUCCESS",
        "symbol": pb.symbol,
        "enabled": pb.enabled,
        "message": f"Pair {pb.symbol} scanner is now {'ENABLED' if pb.enabled else 'DISABLED'}.",
    }


@router.post("/reconcile-mt5")
@brain_router.post("/reconcile-mt5")
def trigger_mt5_reconciliation(db: Session = Depends(get_db)):
    """Manually trigger reconciliation of open trades in MySQL against live MT5 positions."""
    from backend.app.mt5_bridge.deal_reconciler import reconcile_open_trades_with_mt5
    res = reconcile_open_trades_with_mt5(db)
    return res


@router.get("/risk-guardrails")
@brain_router.get("/risk-guardrails")
@router.get("/guardrails")
@brain_router.get("/guardrails")
@router.get("/status")
@brain_router.get("/status")
def get_risk_guardrails(db: Session = Depends(get_db)):
    """Fetch live risk guardrail metrics, portfolio limits, circuit breaker, and cooldown timers."""
    return scheduler.get_guardrail_status(db)


# ============================================================================
# Telegram Notification Center & Template Testing
# ============================================================================

class TelegramConfigUpdateSchema(BaseModel):
    enabled: Optional[bool] = None
    bot_token: Optional[str] = None
    bot_username: Optional[str] = None
    admin_chat_id: Optional[str] = None
    thread_id: Optional[str] = None
    notify_pre_trigger: Optional[bool] = None
    notify_executions: Optional[bool] = None
    notify_be_and_partials: Optional[bool] = None
    notify_closures: Optional[bool] = None
    notify_system_alerts: Optional[bool] = None
    silent_pre_trigger: Optional[bool] = None


class TelegramTestSchema(BaseModel):
    template_type: str = Field(default="EXECUTION", description="SETUP, EXECUTION, LIMIT, BE, TP1, CLOSE, GUARDRAIL")
    symbol: Optional[str] = Field(default="GOLD#", description="Instrument symbol")
    chat_id: Optional[str] = None


@router.get("/telegram/config")
@brain_router.get("/telegram/config")
def get_telegram_config(db: Session = Depends(get_db)):
    """Fetch current Telegram alert configuration and category toggle flags."""
    from backend.app.core.crypto_vault import crypto_vault
    from backend.app.core.config import settings

    st = db.query(AppSettings).filter_by(id=1).first()
    if not st:
        raise HTTPException(status_code=404, detail="AppSettings not found")

    token = ""
    if st.telegram_bot_token_enc:
        try:
            token = crypto_vault.decrypt_secret(st.telegram_bot_token_enc) or ""
        except Exception:
            token = ""
    if not token and settings.TELEGRAM_BOT_TOKEN:
        token = settings.TELEGRAM_BOT_TOKEN

    masked_token = ""
    if token:
        if len(token) > 10:
            masked_token = f"{token[:6]}******{token[-4:]}"
        else:
            masked_token = "******"

    admin_chat = st.telegram_admin_chat_id or settings.TELEGRAM_CHAT_ID or ""

    return {
        "enabled": bool(st.telegram_enabled),
        "bot_token_masked": masked_token,
        "bot_username": st.telegram_bot_username or "",
        "admin_chat_id": admin_chat,
        "thread_id": st.telegram_thread_id or "",
        "notify_pre_trigger": bool(st.telegram_notify_pre_trigger),
        "notify_executions": bool(st.telegram_notify_executions),
        "notify_be_and_partials": bool(st.telegram_notify_be_and_partials),
        "notify_closures": bool(st.telegram_notify_closures),
        "notify_system_alerts": bool(st.telegram_notify_system_alerts),
        "silent_pre_trigger": bool(st.telegram_silent_pre_trigger),
        "is_configured": bool(token and admin_chat),
    }


@router.patch("/telegram/config")
@brain_router.patch("/telegram/config")
def update_telegram_config(payload: TelegramConfigUpdateSchema, db: Session = Depends(get_db)):
    """Update Telegram bot credentials and alert category subscription toggles."""
    from backend.app.core.crypto_vault import crypto_vault

    st = db.query(AppSettings).filter_by(id=1).first()
    if not st:
        raise HTTPException(status_code=404, detail="AppSettings not found")

    if payload.enabled is not None:
        st.telegram_enabled = payload.enabled
    if payload.bot_token is not None:
        clean_token = payload.bot_token.strip()
        if clean_token and "***" not in clean_token and not crypto_vault.is_masked_value(clean_token):
            st.telegram_bot_token_enc = crypto_vault.encrypt_secret(clean_token)
    if payload.bot_username is not None:
        st.telegram_bot_username = payload.bot_username.strip().lstrip("@")
    if payload.admin_chat_id is not None:
        clean_chat = payload.admin_chat_id.strip()
        if clean_chat:
            from backend.app.ai_brain.telegram_notifier import validate_telegram_chat_id
            err = validate_telegram_chat_id(clean_chat, st.telegram_bot_username or "")
            if err:
                raise HTTPException(status_code=400, detail=err)
            st.telegram_admin_chat_id = clean_chat
        else:
            st.telegram_admin_chat_id = None
    if payload.thread_id is not None:
        st.telegram_thread_id = payload.thread_id.strip() or None
    if payload.notify_pre_trigger is not None:
        st.telegram_notify_pre_trigger = payload.notify_pre_trigger
    if payload.notify_executions is not None:
        st.telegram_notify_executions = payload.notify_executions
    if payload.notify_be_and_partials is not None:
        st.telegram_notify_be_and_partials = payload.notify_be_and_partials
    if payload.notify_closures is not None:
        st.telegram_notify_closures = payload.notify_closures
    if payload.notify_system_alerts is not None:
        st.telegram_notify_system_alerts = payload.notify_system_alerts
    if payload.silent_pre_trigger is not None:
        st.telegram_silent_pre_trigger = payload.silent_pre_trigger

    db.commit()
    db.refresh(st)
    return get_telegram_config(db)


@router.post("/telegram/test")
@brain_router.post("/telegram/test")
async def send_telegram_test_preview(payload: TelegramTestSchema, db: Session = Depends(get_db)):
    """Send live preview of an institutional HTML Telegram alert template."""
    import random
    import time
    from backend.app.ai_brain.telegram_notifier import telegram_notifier

    t_type_raw = payload.template_type.upper()
    t_type_aliases = {
        "PRE_TRIGGER": "SETUP",
        "BREAKEVEN": "BE",
        "PARTIAL_TP1": "TP1",
    }
    t_type = t_type_aliases.get(t_type_raw, t_type_raw)
    sym = payload.symbol or "GOLD#"

    cfg = telegram_notifier.get_config(db=db)
    target_chat = payload.chat_id or cfg.get("chat_id")
    if not cfg["bot_token"]:
        raise HTTPException(
            status_code=400,
            detail="Telegram Bot Token is not configured. Please save a valid bot token first.",
        )
    if not target_chat:
        raise HTTPException(
            status_code=400,
            detail="Telegram Chat ID is not configured. Open your bot in Telegram, send /start, and click 'Auto-Detect Chat ID'.",
        )
    from backend.app.ai_brain.telegram_notifier import validate_telegram_chat_id
    chat_err = validate_telegram_chat_id(target_chat, cfg.get("bot_username") or "")
    if chat_err:
        raise HTTPException(status_code=400, detail=chat_err)

    # Dynamic test ticket and price offsets to avoid collisions
    dynamic_ticket = int(time.time() * 10) % 90000000 + 10000000
    jitter = round(random.uniform(-3.0, 3.0), 2)

    common_kwargs = {
        "bypass_dedup": True,
        "bypass_category_check": True,
        "force_send": True,
        "override_chat_id": target_chat,
    }

    ok = False
    try:
        if t_type == "SETUP":
            ok = await telegram_notifier.notify_pre_trigger_setup(
                symbol=sym,
                trade_style="SCALP",
                direction="BUY",
                trigger_zone_price=2645.50 + jitter,
                invalidation_price=2638.00 + jitter,
                trigger_condition="Asian Low Sweep & M5 Bullish FVG Inversion Close",
                readiness_pct=85,
                time_to_trigger_est="15-30m",
                confluence_factors=[
                    "HTF H4 Bullish Order Flow",
                    "Session Low Liquidity Swept",
                    "M5 Imbalance Mitigation in Progress",
                    "Spread Healthy (11 pts)",
                ],
                thesis="Institutional liquidity grab below 2640. Expecting explosive expansion toward London High.",
                silent=False,
                **common_kwargs,
            )
        elif t_type == "EXECUTION":
            ok = await telegram_notifier.notify_trade_executed(
                ticket=dynamic_ticket,
                symbol=sym,
                mode="SCALP",
                direction="BUY",
                lots=0.15,
                entry_price=2648.20 + jitter,
                sl=2642.50 + jitter,
                tp1=2656.75 + jitter,
                tp2=2668.50 + jitter,
                cash_risk=85.50,
                risk_pct=0.50,
                spread_points=12,
                is_limit_order=False,
                confidence=0.88,
                gate_summary={
                    "G1_htf_alignment": True,
                    "G2_liquidity_sweep": True,
                    "G3_fvg_confluence": True,
                    "G4_risk_volatility": True,
                    "G5_spread_session": True,
                },
                ai_summary="Displacement candle confirmed off H1 demand block. Risk strictly capped at 0.50%.",
                **common_kwargs,
            )
        elif t_type == "LIMIT":
            ok = await telegram_notifier.notify_limit_filled_or_expired(
                ticket=dynamic_ticket,
                symbol=sym,
                direction="BUY",
                action="FILLED",
                fill_price=2645.50 + jitter,
                lots=0.15,
                sl=2640.00 + jitter,
                tp1=2653.75 + jitter,
                tp2=2665.00 + jitter,
                **common_kwargs,
            )
        elif t_type == "BE":
            ok = await telegram_notifier.notify_breakeven_locked(
                ticket=dynamic_ticket,
                symbol=sym,
                direction="BUY",
                entry_price=2648.20 + jitter,
                new_sl=2648.50 + jitter,
                current_r=1.05,
                next_target=2656.75 + jitter,
                **common_kwargs,
            )
        elif t_type == "TP1":
            ok = await telegram_notifier.notify_partial_tp1(
                ticket=dynamic_ticket,
                symbol=sym,
                direction="BUY",
                volume_closed=0.09,
                remaining_volume=0.06,
                realized_pnl=76.95,
                trailed_sl=2648.50 + jitter,
                tp2=2668.50 + jitter,
                current_r=1.50,
                **common_kwargs,
            )
        elif t_type == "CLOSE":
            ok = await telegram_notifier.notify_trade_closed(
                ticket=dynamic_ticket,
                symbol=sym,
                mode="SCALP",
                direction="BUY",
                entry_price=2648.20 + jitter,
                exit_price=2668.50 + jitter,
                gross_pnl=304.50,
                commission=0.00,
                swap=-2.15,
                net_pnl=302.35,
                r_multiple=3.54,
                exit_reason="TP2_HIT",
                hold_duration_str="1h 14m",
                prior_partial_pnl=76.95,
                today_scorecard={"wins": 4, "losses": 1, "net_pnl": 412.80, "open_positions": 2},
                **common_kwargs,
            )
        elif t_type == "GUARDRAIL":
            ok = await telegram_notifier.notify_system_guardrail(
                alert_type="CIRCUIT_BREAKER",
                title="Daily Drawdown -3.00% Circuit Breaker Active",
                details="Account daily drawdown touched -$312.40 (-3.12%). All autonomous scanning paused until 00:05 UTC next session.",
                action_taken="Autonomous Order Entry HALTED",
                severity="CRITICAL",
                **common_kwargs,
            )
        else:
            raise HTTPException(status_code=400, detail=f"Unknown template_type: {t_type}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending test Telegram preview: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Telegram test failed: {str(e)}")

    if not ok:
        last_err = telegram_notifier.get_last_error()
        err_msg = f"Failed to deliver Telegram message: {last_err}" if last_err else "Failed to deliver Telegram message. Check bot token, chat ID permissions, or network connectivity."
        raise HTTPException(status_code=500, detail=err_msg)

    return {
        "status": "SUCCESS",
        "template_type": t_type,
        "symbol": sym,
        "message": f"Successfully delivered institutional {t_type} alert preview to Telegram.",
    }


@router.post("/telegram/detect-chat-id")
@brain_router.post("/telegram/detect-chat-id")
async def detect_telegram_chat_id(db: Session = Depends(get_db)):
    """Auto-detect bot username via getMe and real numeric user/group Chat IDs via getUpdates."""
    from backend.app.ai_brain.telegram_notifier import telegram_notifier, validate_telegram_chat_id

    cfg = telegram_notifier.get_config(db=db)
    token = cfg.get("bot_token") or ""
    if not token:
        raise HTTPException(
            status_code=400,
            detail="Telegram Bot Token is not configured. Save your BotFather token first.",
        )

    info = await telegram_notifier.detect_chat_ids(token)
    bot_username = info.get("bot_username") or ""
    chats = info.get("chats") or []

    st = db.query(AppSettings).filter_by(id=1).first()
    if st:
        if bot_username and st.telegram_bot_username != bot_username:
            st.telegram_bot_username = bot_username
        # Auto-save detected chat_id if one was found and current admin_chat_id is blank or invalid
        if chats:
            cur_admin = (st.telegram_admin_chat_id or "").strip()
            if not cur_admin or validate_telegram_chat_id(cur_admin, bot_username) is not None:
                st.telegram_admin_chat_id = chats[-1]["chat_id"]
        db.commit()

    if not chats:
        bot_ref = f"@{bot_username}" if bot_username else "your Telegram bot"
        return {
            "status": "NO_MESSAGES_YET",
            "bot_username": bot_username,
            "detected_chat_id": None,
            "chats": [],
            "message": f"Bot {bot_ref} is connected! Open {bot_ref} in Telegram, tap Start (send /start), then click Auto-Detect Chat ID again.",
        }

    chosen = chats[-1]
    return {
        "status": "SUCCESS",
        "bot_username": bot_username,
        "detected_chat_id": chosen["chat_id"],
        "chats": chats,
        "message": f"Detected numeric Chat ID {chosen['chat_id']} ({chosen.get('title') or chosen.get('username') or chosen['type']}) and saved automatically.",
    }


# =========================================================================
# SAVED STRATEGIES & TESTED PNL VAULT (Empirical Scorecard Store)
# =========================================================================

class SavedStrategyCreateSchema(BaseModel):
    name: str = Field(..., max_length=128)
    strategy_code: str
    mode: str = Field("SCALP", max_length=16)  # SCALP, SWING, BOTH
    planning_tf: str = Field("M15", max_length=16)
    execution_tf: str = Field("M5", max_length=16)
    symbols: Optional[List[str]] = None
    rules_summary: Optional[str] = None
    prompt_template: Optional[str] = None
    tested_net_pnl: float = 0.0
    profit_factor: float = 1.0
    win_rate_pct: float = 50.0
    total_r: float = 0.0
    max_drawdown_pct: float = 0.0
    sample_trades_count: int = 0
    test_source: str = "BACKTEST_XM"
    is_active_live: bool = False


class SavedStrategyApplySchema(BaseModel):
    symbols: Optional[List[str]] = None
    mode: Optional[str] = None


def _resolve_saved_strategy_lifecycle(s: SavedStrategy, db: Optional[Session]) -> tuple[Optional[int], Optional[str]]:
    """Resolve lifecycle stage strictly from `combination_lifecycle` (single source of truth for LIVE badge)."""
    if db is None:
        return getattr(s, "combination_id", None), None
    from backend.app.db.models import Combination, CombinationLifecycle
    from backend.app.strategy_factory.promotion_manager import get_latest_lifecycle

    combo_id = getattr(s, "combination_id", None)
    if combo_id is None:
        # Try to match by strategy name / id in combinations if already evaluated by StrategyFactory
        c = (
            db.query(Combination)
            .filter(Combination.strategy_id == s.name)
            .order_by(Combination.id.desc())
            .first()
        )
        if c is not None:
            combo_id = c.id
    if combo_id is None:
        return None, None
    lc = get_latest_lifecycle(db, int(combo_id))
    return int(combo_id), (lc.status.upper() if lc else None)


def _serialize_saved_strategy(s: SavedStrategy, db: Optional[Session] = None) -> Dict[str, Any]:
    from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES, cap_profit_factor

    symbols_list = []
    if s.symbols_json:
        try:
            symbols_list = json.loads(s.symbols_json)
        except Exception:
            symbols_list = [s.symbols_json]

    sample_trades = int(s.sample_trades_count or 0)
    insuff = sample_trades < MIN_EVIDENCE_TRADES
    combo_id, lifecycle_stage = _resolve_saved_strategy_lifecycle(s, db)
    # Hard safety invariant #3: LIVE badge ONLY when combination_lifecycle stage is LIVE or LIVE_SMALL
    is_live_verified = lifecycle_stage in ("LIVE", "LIVE_SMALL")
    can_promote_shadow = (not insuff) and (combo_id is not None) and (lifecycle_stage in ("BACKTEST_PASSED", "VALIDATED"))

    return {
        "id": s.id,
        "name": s.name,
        "strategy_code": s.strategy_code,
        "mode": s.mode,
        "planning_tf": s.planning_tf,
        "execution_tf": s.execution_tf,
        "symbols": symbols_list,
        "rules_summary": s.rules_summary or "",
        "prompt_template": s.prompt_template or "",
        "tested_net_pnl": float(s.tested_net_pnl),
        "profit_factor": cap_profit_factor(s.profit_factor),
        "win_rate_pct": float(s.win_rate_pct),
        "total_r": float(s.total_r),
        "max_drawdown_pct": float(s.max_drawdown_pct),
        "sample_trades_count": sample_trades,
        "test_source": s.test_source,
        "tested_at_ist": to_ist_str(s.tested_at_utc),
        "is_active_live": is_live_verified,
        "lifecycle_stage": lifecycle_stage,
        "combination_id": combo_id,
        "insufficient_evidence": insuff,
        "evidence_status": "INSUFFICIENT_EVIDENCE" if insuff else "SUFFICIENT",
        "can_promote": can_promote_shadow,
        "rank": None,
        "created_at_ist": to_ist_str(s.created_at_utc),
    }


@brain_router.get("/saved-strategies")
@router.get("/saved-strategies")
def list_saved_strategies(db: Session = Depends(get_db)):
    """List all saved empirical strategies in the Tested PnL Vault.

    Safety invariants:
      - Strategies with <100 trades show INSUFFICIENT_EVIDENCE and are never ranked or promotable.
      - Profit Factor is strictly capped (never 99).
      - `is_active_live` is True ONLY when `combination_lifecycle` stage is LIVE or LIVE_SMALL.
    """
    strategies = db.query(SavedStrategy).order_by(SavedStrategy.tested_net_pnl.desc()).all()
    items = [_serialize_saved_strategy(s, db=db) for s in strategies]
    items.sort(key=lambda x: (1 if x["insufficient_evidence"] else 0, -x["tested_net_pnl"]))
    rank_n = 0
    for it in items:
        if not it["insufficient_evidence"]:
            rank_n += 1
            it["rank"] = rank_n
    return items


@brain_router.post("/saved-strategies")
@router.post("/saved-strategies")
def create_saved_strategy(payload: SavedStrategyCreateSchema, db: Session = Depends(get_db)):
    """Save/bookmark strategy with verified empirical backtest metrics into vault."""
    from backend.app.strategy_lab.sandbox import validate_strategy_ast
    from backend.app.strategy_factory.metrics import cap_profit_factor

    is_valid, err_msg, _ = validate_strategy_ast(payload.strategy_code)
    if not is_valid:
        raise HTTPException(status_code=400, detail=f"AST Security validation failed: {err_msg}")

    symbols_json = json.dumps(payload.symbols or ["EURUSD#", "GOLD#", "OILCash#", "BTCUSD#", "ETHUSD#"])

    record = SavedStrategy(
        name=payload.name,
        strategy_code=payload.strategy_code,
        mode=payload.mode.upper(),
        planning_tf=payload.planning_tf,
        execution_tf=payload.execution_tf,
        symbols_json=symbols_json,
        rules_summary=payload.rules_summary,
        prompt_template=payload.prompt_template,
        tested_net_pnl=Decimal(str(payload.tested_net_pnl)),
        profit_factor=Decimal(str(cap_profit_factor(payload.profit_factor))),
        win_rate_pct=Decimal(str(payload.win_rate_pct)),
        total_r=Decimal(str(payload.total_r)),
        max_drawdown_pct=Decimal(str(payload.max_drawdown_pct)),
        sample_trades_count=payload.sample_trades_count,
        test_source=payload.test_source,
        is_active_live=False,  # Strictly governed by combination_lifecycle (never self-asserted)
        created_at_utc=now_utc(),
        tested_at_utc=now_utc(),
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    return {
        "status": "SUCCESS",
        "message": f"Strategy '{record.name}' saved to Tested PnL Vault.",
        "strategy": _serialize_saved_strategy(record, db=db),
    }


class SendToShadowSchema(BaseModel):
    combination_id: Optional[int] = None
    approved_by: Optional[str] = "operator"
    reason: Optional[str] = "Sent to SHADOW from Strategy Vault"


@brain_router.post("/saved-strategies/{strategy_id}/send-to-shadow")
@router.post("/saved-strategies/{strategy_id}/send-to-shadow")
def send_saved_strategy_to_shadow(
    strategy_id: int,
    payload: Optional[SendToShadowSchema] = None,
    db: Session = Depends(get_db),
):
    """Send a factory-validated vault strategy to signal-only SHADOW via PromotionManager.

    Hard safety gates:
      - Requires >= 100 trades (otherwise 400 INSUFFICIENT_EVIDENCE).
      - Requires a linked factory-validated Combination (BACKTEST_PASSED / VALIDATED).
      - Strictly promotes to SHADOW (zero orders). LIVE is only reachable via manual Phase 5 gate.
    """
    from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES
    from backend.app.strategy_factory.promotion_manager import (
        InvalidStageTransitionError,
        ManualApprovalRequiredError,
        PromotionCriteriaNotMetError,
        promotion_manager,
    )

    saved = db.query(SavedStrategy).filter_by(id=strategy_id).first()
    if not saved:
        raise HTTPException(status_code=404, detail=f"SavedStrategy #{strategy_id} not found in vault")

    sample_trades = int(saved.sample_trades_count or 0)
    if sample_trades < MIN_EVIDENCE_TRADES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"INSUFFICIENT_EVIDENCE: Strategy '{saved.name}' has only {sample_trades} trades "
                f"(minimum {MIN_EVIDENCE_TRADES} required before SHADOW promotion)."
            ),
        )

    req = payload or SendToShadowSchema()
    combo_id = req.combination_id or getattr(saved, "combination_id", None)
    if combo_id is None:
        combo_id, _ = _resolve_saved_strategy_lifecycle(saved, db)
    if combo_id is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "FACTORY_VALIDATION_REQUIRED: This vault card is not linked to a Strategy Factory "
                "combination. Run it through the AI Strategy Lab / Strategy Factory first so it passes "
                "WF, ToD costs, stress, DSR/FDR, and Holdout before entering SHADOW."
            ),
        )

    try:
        res = promotion_manager.promote_combination(
            db,
            combination_id=int(combo_id),
            target_status="SHADOW",
            approved_by=req.approved_by or "operator",
            manual_approval=True,
            reason=req.reason or f"Sent vault strategy '{saved.name}' to SHADOW",
            caller="operator_vault",
        )
    except ManualApprovalRequiredError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (PromotionCriteriaNotMetError, InvalidStageTransitionError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    saved.combination_id = int(combo_id)
    saved.is_active_live = False
    db.commit()
    return {
        "status": "SUCCESS",
        "message": f"Strategy '{saved.name}' (Combination #{combo_id}) moved to signal-only SHADOW.",
        "strategy_id": saved.id,
        "combination_id": int(combo_id),
        "lifecycle_stage": res.get("new_status", "SHADOW"),
        "promotion": res,
    }


@brain_router.post("/saved-strategies/{strategy_id}/apply")
@router.post("/saved-strategies/{strategy_id}/apply")
def apply_saved_strategy(
    strategy_id: int,
    payload: Optional[SavedStrategyApplySchema] = None,
    db: Session = Depends(get_db),
):
    """
    Deploy saved strategy to live scanner for its configured or requested symbols.
    Links strategy to TradingPairBot in MySQL and activates multi-timeframe scanning.
    """
    saved = db.query(SavedStrategy).filter_by(id=strategy_id).first()
    if not saved:
        raise HTTPException(status_code=404, detail=f"SavedStrategy #{strategy_id} not found in vault")

    # 1. Sync or create corresponding StrategyScript
    script = db.query(StrategyScript).filter_by(name=saved.name).first()
    if not script:
        script = StrategyScript(
            name=saved.name,
            description=saved.rules_summary or f"Empirical strategy imported from Vault #{saved.id}",
            target_mode=saved.mode,
            python_code=saved.strategy_code,
            default_params_json="{}",
            is_builtin=False,
            created_at_utc=now_utc(),
        )
        db.add(script)
        db.commit()
        db.refresh(script)
    else:
        script.python_code = saved.strategy_code
        script.target_mode = saved.mode
        db.commit()

    # 2. Determine target symbols
    target_symbols = []
    if payload and payload.symbols:
        target_symbols = payload.symbols
    elif saved.symbols_json:
        try:
            target_symbols = json.loads(saved.symbols_json)
        except Exception:
            target_symbols = [saved.symbols_json]

    if not target_symbols:
        target_symbols = ["EURUSD#", "GOLD#", "OILCash#", "BTCUSD#", "ETHUSD#"]

    mode_to_apply = (payload.mode if payload and payload.mode else saved.mode).upper()

    applied_pairs = []
    for sym in target_symbols:
        clean = sym.rstrip("#")
        pair = (
            db.query(TradingPairBot)
            .filter((TradingPairBot.symbol == sym) | (TradingPairBot.symbol == clean) | (TradingPairBot.symbol == f"{clean}#"))
            .first()
        )
        if pair:
            if mode_to_apply in ("SCALP", "BOTH"):
                pair.scalp_strategy_id = script.id
                pair.scalp_enabled = True
            if mode_to_apply in ("SWING", "BOTH"):
                pair.swing_strategy_id = script.id
                pair.swing_enabled = True
            applied_pairs.append(pair.symbol)

    # 3. Update AppSettings scanner timeframes
    app_settings = db.query(AppSettings).filter_by(id=1).first()
    if app_settings:
        if mode_to_apply in ("SCALP", "BOTH"):
            app_settings.scalp_planning_tf = saved.planning_tf
            app_settings.scalp_execution_tf = saved.execution_tf
        if mode_to_apply in ("SWING", "BOTH"):
            app_settings.swing_planning_tf = saved.planning_tf
            app_settings.swing_execution_tf = saved.execution_tf

    # 4. Never self-assert LIVE badge from legacy apply; LIVE is strictly governed by combination_lifecycle
    saved.is_active_live = False
    db.commit()

    # 5. Purge stale scanner cache
    try:
        cache_manager.purge_stale_entries(force_all=True, reason="STRATEGY_DEPLOYED", db=db)
    except Exception as e:
        logger.debug(f"Cache purge on strategy apply: {e}")

    return {
        "status": "SUCCESS",
        "message": f"Strategy '{saved.name}' deployed to live scanner across {len(applied_pairs)} symbols.",
        "strategy_id": saved.id,
        "script_id": script.id,
        "mode": mode_to_apply,
        "planning_tf": saved.planning_tf,
        "execution_tf": saved.execution_tf,
        "applied_pairs": applied_pairs,
    }


@brain_router.delete("/saved-strategies/{strategy_id}")
@router.delete("/saved-strategies/{strategy_id}")
def delete_saved_strategy(strategy_id: int, db: Session = Depends(get_db)):
    """Delete a strategy from the Tested PnL Vault."""
    saved = db.query(SavedStrategy).filter_by(id=strategy_id).first()
    if not saved:
        raise HTTPException(status_code=404, detail=f"SavedStrategy #{strategy_id} not found")

    db.delete(saved)
    db.commit()
    return {"status": "SUCCESS", "message": f"Strategy #{strategy_id} removed from vault."}


# =========================================================================
# LIVE POSITION MONITOR & 1-CLICK OVERRIDE CONTROLS
# =========================================================================

@brain_router.get("/positions/monitor-events")
@router.get("/positions/monitor-events")
def get_position_monitor_events():
    """Return recent HWM SL ratchets, adverse BOS cuts, and reversal exit events."""
    from backend.app.ai_brain.position_manager import position_manager
    return {"events": position_manager.get_recent_events(limit=30)}


async def _modify_position_sl_helper(ticket: int, mode: str, db: Session) -> Dict[str, Any]:
    """Shared helper for Move SL to BE, Lock +0.5R, and Attach 1.5x ATR SL."""
    import MetaTrader5 as mt5
    from backend.app.mt5_bridge.mt5_actor import mt5_actor
    from backend.app.ai_brain.position_manager import position_manager

    if not mt5_connector.is_connected:
        raise HTTPException(status_code=400, detail="MT5 terminal is disconnected")

    trade = db.query(TradeLedger).filter(TradeLedger.position_id == ticket).first()

    def _exec():
        if not mt5.terminal_info():
            return {"ok": False, "error": "MT5 terminal offline"}
        positions = mt5.positions_get(ticket=ticket)
        if not positions:
            return {"ok": False, "error": f"Position #{ticket} not found on MT5"}
        pos = positions[0]
        sym = pos.symbol
        info = mt5.symbol_info(sym)
        tick = mt5.symbol_info_tick(sym)
        digits = getattr(info, "digits", 2)
        point = getattr(info, "point", 10 ** -digits) or (10 ** -digits)
        stops_dist = max(getattr(info, "trade_stops_level", 0), 0) * point
        tick_size = getattr(info, "trade_tick_size", 0.0) or point
        is_buy = pos.type == 0
        entry_p = float(pos.price_open)
        cur_p = float(pos.price_current)
        cur_bid = float(tick.bid) if tick and tick.bid > 0 else cur_p
        cur_ask = float(tick.ask) if tick and tick.ask > 0 else cur_p
        spread = max(0.0, cur_ask - cur_bid) if tick else (0.01 if digits == 2 else 0.0001)

        if mode == "BE":
            init_sl = float(trade.initial_sl or trade.sl) if trade else float(pos.sl or 0.0)
            sl_dist = abs(entry_p - init_sl) if init_sl > 0 else spread * 5
            buf = spread + (0.05 * sl_dist)
            new_sl = entry_p + buf if is_buy else entry_p - buf
            label = "BE Locked"
        elif mode == "LOCK_05R":
            init_sl = float(trade.initial_sl or trade.sl) if trade else float(pos.sl or 0.0)
            sl_dist = abs(entry_p - init_sl) if init_sl > 0 else abs(cur_p - entry_p)
            if sl_dist <= 0:
                return {"ok": False, "error": "Cannot compute +0.5R without initial SL distance"}
            new_sl = entry_p + 0.50 * sl_dist if is_buy else entry_p - 0.50 * sl_dist
            label = "+0.50R Manual Lock"
        elif mode == "ATTACH_ATR":
            import pandas as pd
            from backend.app.strategy_lab.indicators import atr as calc_atr
            rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M15, 0, 30)
            atr_val = float(calc_atr(pd.DataFrame(rates), 14).iloc[-1]) if rates is not None and len(rates) >= 20 else (spread * 12)
            atr_dist = max(1.5 * atr_val, stops_dist + (spread * 2.0) + (5 * point))
            new_sl = (cur_bid - atr_dist) if is_buy else (cur_ask + atr_dist)
            label = "1.5x ATR SL Attached"
        else:
            return {"ok": False, "error": f"Unknown mode {mode}"}

        # Snap to broker tick_size and digits
        if tick_size > 0:
            new_sl = round(round(new_sl / tick_size) * tick_size, digits)
        else:
            new_sl = round(new_sl, digits)

        # Pre-validate against broker stops_level to prevent MT5 retcode=10016 (INVALID_STOPS)
        min_gap = stops_dist + (2 * point)
        if is_buy and new_sl > (cur_bid - min_gap):
            return {
                "ok": False,
                "error": f"Cannot set {label}: current Bid ({cur_bid:.{digits}f}) must be above {(new_sl + min_gap):.{digits}f} (respecting broker stops level).",
            }
        if (not is_buy) and new_sl < (cur_ask + min_gap):
            return {
                "ok": False,
                "error": f"Cannot set {label}: current Ask ({cur_ask:.{digits}f}) must be below {(new_sl - min_gap):.{digits}f} (respecting broker stops level).",
            }

        if round(float(pos.sl or 0.0), digits) == new_sl:
            return {"ok": True, "symbol": sym, "new_sl": new_sl, "label": label}

        res = mt5.order_send({
            "action": mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "symbol": sym,
            "sl": new_sl,
            "tp": float(pos.tp),
        })
        if res and res.retcode in (10009, 10025):
            return {"ok": True, "symbol": sym, "new_sl": new_sl, "label": label}
        return {
            "ok": False,
            "error": f"MT5 order_send failed (retcode={getattr(res, 'retcode', None)}, comment={getattr(res, 'comment', '')})",
        }

    result = await mt5_actor.run_position(_exec)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "MT5 modification failed"))

    if trade:
        trade.sl = Decimal(str(result["new_sl"]))
        if mode == "ATTACH_ATR" and (not trade.initial_sl or float(trade.initial_sl) <= 0):
            trade.initial_sl = Decimal(str(result["new_sl"]))
        db.commit()

    telem = position_manager.get_position_telemetry(ticket)
    telem["sl_floor_label"] = result["label"]
    position_manager._hwm_cache[ticket] = telem
    position_manager._record_event({
        "type": f"MANUAL_{mode}",
        "symbol": result["symbol"],
        "ticket": ticket,
        "message": f"{result['label']} at {result['new_sl']}",
        "timestamp_ist": to_ist_str(now_utc()),
    })
    return {"status": "SUCCESS", "ticket": ticket, **result}


@brain_router.post("/positions/{ticket}/breakeven")
@router.post("/positions/{ticket}/breakeven")
async def move_position_to_breakeven(ticket: int, db: Session = Depends(get_db)):
    return await _modify_position_sl_helper(ticket, "BE", db)


@brain_router.post("/positions/{ticket}/lock-profit")
@router.post("/positions/{ticket}/lock-profit")
async def lock_position_half_r(ticket: int, db: Session = Depends(get_db)):
    return await _modify_position_sl_helper(ticket, "LOCK_05R", db)


@brain_router.post("/positions/{ticket}/attach-sl")
@router.post("/positions/{ticket}/attach-sl")
async def attach_atr_sl_to_position(ticket: int, db: Session = Depends(get_db)):
    return await _modify_position_sl_helper(ticket, "ATTACH_ATR", db)


@brain_router.post("/positions/{ticket}/partial-close")
@router.post("/positions/{ticket}/partial-close")
async def partial_close_position_50(ticket: int, db: Session = Depends(get_db)):
    import MetaTrader5 as mt5
    from backend.app.mt5_bridge.mt5_actor import mt5_actor

    if not mt5_connector.is_connected:
        raise HTTPException(status_code=400, detail="MT5 terminal is disconnected")

    def _close_half():
        if not mt5.terminal_info():
            return {"ok": False, "error": "MT5 offline"}
        positions = mt5.positions_get(ticket=ticket)
        if not positions:
            return {"ok": False, "error": f"Position #{ticket} not found"}
        pos = positions[0]
        sym = pos.symbol
        info = mt5.symbol_info(sym)
        tick = mt5.symbol_info_tick(sym)
        vol_min = getattr(info, "volume_min", 0.01) or 0.01
        vol_step = getattr(info, "volume_step", 0.01) or 0.01
        vol_decimals = max(2, len(str(vol_step).split(".")[1]) if "." in str(vol_step) else 0)
        digits = getattr(info, "digits", 2)
        target_vol = round(round((pos.volume * 0.50) / vol_step) * vol_step, vol_decimals)
        rem_vol = round(pos.volume - target_vol, vol_decimals)
        if pos.volume < (2 * vol_min) or target_vol < vol_min or rem_vol < vol_min:
            return {
                "ok": False,
                "error": f"Position volume ({pos.volume} lots) is below minimum splittable size ({round(2 * vol_min, vol_decimals)} lots). Use Close Now instead.",
            }
        is_buy = pos.type == 0
        price = (tick.bid if is_buy else tick.ask) if tick else float(pos.price_current)
        filling = mt5.ORDER_FILLING_IOC
        if info and hasattr(info, "filling_mode"):
            fm = info.filling_mode
            filling = mt5.ORDER_FILLING_IOC if (fm & 2) else (mt5.ORDER_FILLING_FOK if (fm & 1) else mt5.ORDER_FILLING_RETURN)
        res = mt5.order_send({
            "action": mt5.TRADE_ACTION_DEAL,
            "position": ticket,
            "symbol": sym,
            "volume": float(target_vol),
            "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
            "price": round(price, digits),
            "deviation": 20,
            "magic": pos.magic,
            "type_filling": filling,
            "comment": "MANUAL_PARTIAL_50PCT",
        })
        if res and res.retcode == 10009:
            return {"ok": True, "symbol": sym, "closed_volume": target_vol, "remaining_volume": round(pos.volume - target_vol, 2)}
        return {"ok": False, "error": f"MT5 partial close failed (retcode={getattr(res, 'retcode', None)})"}

    res = await mt5_actor.run_position(_close_half)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Partial close failed"))
    trade = db.query(TradeLedger).filter(TradeLedger.position_id == ticket).first()
    if trade:
        trade.lots = Decimal(str(res["remaining_volume"]))
        trade.status = "PARTIAL_TP1"
        db.commit()
    return {"status": "SUCCESS", "ticket": ticket, **res}


@brain_router.post("/positions/{ticket}/close")
@router.post("/positions/{ticket}/close")
async def close_position_now(ticket: int):
    ok, msg = await mt5_connector.close_single_position(ticket)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "SUCCESS", "ticket": ticket, "message": msg}


# ============================================================================
# PHASE 1: Armed M1 TradePlans & Transparent M15 Swing Target Provenance
# ============================================================================

@router.get("/trade-plans")
@brain_router.get("/trade-plans")
def list_trade_plans(
    symbol: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 30,
    db: Session = Depends(get_db),
):
    """List Stage-A armed/recent M1 TradePlans with their M15 structural target candidates."""
    from backend.app.db.models import TradePlan

    q = db.query(TradePlan)
    if symbol:
        clean = symbol.rstrip("#")
        q = q.filter((TradePlan.symbol == symbol) | (TradePlan.symbol == clean) | (TradePlan.symbol == f"{clean}#"))
    if status:
        q = q.filter(TradePlan.status == status.upper())
    rows = q.order_by(TradePlan.armed_at_utc.desc()).limit(limit).all()
    out = []
    for p in rows:
        cands = {}
        if p.candidates_json:
            try:
                cands = json.loads(p.candidates_json)
            except Exception:
                cands = {}
        out.append({
            "id": p.id,
            "account_type": p.account_type,
            "symbol": p.symbol,
            "mode": p.mode,
            "direction": p.direction,
            "status": p.status,
            "zone_low": float(p.zone_low),
            "zone_high": float(p.zone_high),
            "invalidation_price": float(p.invalidation_price),
            "required_trigger_type": p.required_trigger_type,
            "candidate_sl": float(p.candidate_sl) if p.candidate_sl else None,
            "candidate_tp1": float(p.candidate_tp1) if p.candidate_tp1 else None,
            "candidate_tp2": float(p.candidate_tp2) if p.candidate_tp2 else None,
            "m15_candidates": cands,
            "htf_bias_consensus": p.htf_bias_consensus,
            "setup_archetype": p.setup_archetype,
            "confidence": float(p.confidence or 0.0),
            "ttl_minutes": p.ttl_minutes,
            "armed_at_ist": to_ist_str(p.armed_at_utc),
            "expires_at_ist": to_ist_str(p.expires_at_utc),
            "invalidation_reason": p.invalidation_reason,
            "thesis_text": p.thesis_text,
        })
    return {"plans": out, "count": len(out)}


@router.get("/m15-targets/{symbol}")
@brain_router.get("/m15-targets/{symbol}")
async def get_m15_swing_targets_preview(
    symbol: str,
    direction: str = "BUY",
    mode: str = "SCALP",
    db: Session = Depends(get_db),
):
    """Compute and return transparent M15 swing targets & HTF (H4/H2/H1) consensus for the UI."""
    from backend.app.ai_brain.market_packet import market_packet_compiler
    from backend.app.ai_brain.swing_structure_engine import (
        compute_htf_bias_consensus,
        compute_short_horizon_targets,
    )

    resolved = resolve_broker_symbol(symbol, db)
    st = db.query(AppSettings).filter_by(id=1).first()
    cap_n = float(getattr(st, "m15_tp2_atr_cap_mult", 6.0) or 6.0) if st else 6.0

    df_m15 = await market_packet_compiler.fetch_timeframe_bars(resolved, "M15", count=150)
    df_m1 = await market_packet_compiler.fetch_timeframe_bars(resolved, "M1", count=60)
    df_h1 = await market_packet_compiler.fetch_timeframe_bars(resolved, "H1", count=100)
    df_h2 = await market_packet_compiler.fetch_timeframe_bars(resolved, "H2", count=100)
    df_h4 = await market_packet_compiler.fetch_timeframe_bars(resolved, "H4", count=100)
    df_d1 = await market_packet_compiler.fetch_timeframe_bars(resolved, "D1", count=30)

    bid, ask, sp_pts = await market_packet_compiler.fetch_live_tick(resolved)
    entry_ref = (ask if direction.upper() == "BUY" else bid)
    if entry_ref <= 0 and df_m15 is not None and len(df_m15) > 0:
        entry_ref = float(df_m15["close"].iloc[-1])

    consensus = compute_htf_bias_consensus(df_h4=df_h4, df_h2=df_h2, df_h1=df_h1, exclude_forming=True, symbol=resolved)
    targets = (
        compute_short_horizon_targets(
            symbol=resolved,
            direction=direction,
            entry=entry_ref,
            mode=mode,
            df_m15=df_m15,
            df_m1=df_m1,
            df_h1=df_h1,
            df_h4=df_h4,
            df_d1=df_d1,
            exclude_forming=True,
            spread_price=max(0.0, ask - bid),
            max_atr_mult_n=cap_n,
        )
        if entry_ref > 0
        else {"valid_target": False, "rejection_reason": "No live M15 data available."}
    )
    return {
        "symbol": resolved,
        "direction": direction.upper(),
        "mode": mode.upper(),
        "entry_ref": entry_ref,
        "spread_points": sp_pts,
        "htf_bias_consensus": consensus,
        "targets": targets,
    }


# ============================================================================
# PHASE 4: Trade Autopsies, 18-Category Mistake Taxonomy & Whitelisted Rules
# ============================================================================

class CandidateRuleSchema(BaseModel):
    rule_code: str
    symbol: str
    mode: str = "SCALP"
    condition_json: Dict[str, Any]
    action_json: Dict[str, Any]
    min_supporting_losses: int = 3
    min_winners_preserved_pct: float = 85.0


@router.post("/autopsies/analyze-trade/{trade_id}")
@brain_router.post("/autopsies/analyze-trade/{trade_id}")
def analyze_live_trade_autopsy(trade_id: int, db: Session = Depends(get_db)):
    """Build and persist a leak-free forensic TradeAutopsy for a closed live TradeLedger row."""
    from backend.app.ai_brain.forensic_learner import forensic_learner

    trade = db.query(TradeLedger).filter_by(id=trade_id).first()
    if not trade:
        raise HTTPException(status_code=404, detail=f"Trade #{trade_id} not found.")

    pre_pkt, post_pkt = forensic_learner.build_autopsy_packets_from_trade_ledger(trade, db)
    autopsy, rule = forensic_learner.run_trade_autopsy(
        pre_entry_packet=pre_pkt,
        post_entry_packet=post_pkt,
        db=db,
        source="LIVE",
        trade_ledger_id=trade.id,
        auto_propose_rule=True,
    )
    return {
        "status": "COMPLETED",
        "autopsy_id": autopsy.id,
        "symbol": autopsy.symbol,
        "mistake_category": autopsy.mistake_category,
        "severity": autopsy.severity,
        "avoidable_at_entry": autopsy.avoidable_at_entry,
        "evidence_text": autopsy.evidence_text,
        "outcome_summary": autopsy.outcome_summary,
        "proposed_rule_code": autopsy.proposed_rule_code,
        "proposed_rule_status": rule.status if rule else None,
    }


@router.post("/autopsies/analyze-backtest/{run_id}")
@brain_router.post("/autopsies/analyze-backtest/{run_id}")
def analyze_backtest_run_losses(
    run_id: int,
    min_supporting_losses: int = 3,
    min_winners_preserved_pct: float = 85.0,
    db: Session = Depends(get_db),
):
    """Run leak-free forensic autopsies on all losing / BE-stopped / low-R trades from a BacktestRun."""
    from backend.app.ai_brain.forensic_learner import forensic_learner

    try:
        res = forensic_learner.analyze_backtest_losses(
            backtest_run_id=run_id,
            db=db,
            min_supporting_losses=min_supporting_losses,
            min_winners_preserved_pct=min_winners_preserved_pct,
        )
        return {"status": "COMPLETED", **res}
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))


@router.get("/autopsies")
@brain_router.get("/autopsies")
def list_trade_autopsies(
    symbol: Optional[str] = None,
    mode: Optional[str] = None,
    mistake_category: Optional[str] = None,
    source: Optional[str] = None,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    """List TradeAutopsy rows with filters plus mistake-category breakdown counts for the AI Learning UI."""
    from backend.app.db.models import TradeAutopsy
    from backend.app.ai_brain.forensic_learner import MISTAKE_TAXONOMY

    q = db.query(TradeAutopsy)
    if symbol:
        clean = symbol.rstrip("#")
        q = q.filter((TradeAutopsy.symbol == symbol) | (TradeAutopsy.symbol == clean) | (TradeAutopsy.symbol == f"{clean}#"))
    if mode:
        q = q.filter(TradeAutopsy.mode == mode.upper())
    if mistake_category:
        q = q.filter(TradeAutopsy.mistake_category == mistake_category.upper())
    if source:
        q = q.filter(TradeAutopsy.source == source.upper())

    rows = q.order_by(TradeAutopsy.created_at_utc.desc()).limit(limit).all()
    breakdown: Dict[str, int] = {}
    items = []
    for a in rows:
        breakdown[a.mistake_category] = breakdown.get(a.mistake_category, 0) + 1
        items.append({
            "id": a.id,
            "source": a.source,
            "trade_ledger_id": a.trade_ledger_id,
            "backtest_run_id": a.backtest_run_id,
            "symbol": a.symbol,
            "mode": a.mode,
            "direction": a.direction,
            "mistake_category": a.mistake_category,
            "severity": a.severity,
            "avoidable_at_entry": a.avoidable_at_entry,
            "evidence_text": a.evidence_text,
            "outcome_summary": a.outcome_summary,
            "proposed_rule_code": a.proposed_rule_code,
            "pre_entry_packet": json.loads(a.pre_entry_packet_json) if a.pre_entry_packet_json else {},
            "post_entry_packet": json.loads(a.post_entry_packet_json) if a.post_entry_packet_json else {},
            "created_at_ist": to_ist_str(a.created_at_utc),
        })

    return {
        "autopsies": items,
        "count": len(items),
        "mistake_breakdown": breakdown,
        "taxonomy": list(MISTAKE_TAXONOMY),
    }


@router.post("/rules/validate-candidate")
@brain_router.post("/rules/validate-candidate")
def create_and_validate_candidate_rule(payload: CandidateRuleSchema, db: Session = Depends(get_db)):
    """Validate a candidate rule against strict Phase 4.3 whitelist and run Phase 4.4 shadow validation."""
    from backend.app.ai_brain.forensic_learner import forensic_learner, validate_whitelisted_rule

    wl_ok, wl_msg = validate_whitelisted_rule(payload.condition_json, payload.action_json)
    if not wl_ok:
        raise HTTPException(status_code=400, detail={"error": "RULE_WHITELIST_REJECTED", "message": wl_msg})

    resolved_sym = resolve_broker_symbol(payload.symbol, db)
    existing = db.query(LearnedPairRule).filter_by(rule_code=payload.rule_code).first()
    if existing:
        rule = existing
        rule.condition_json = json.dumps(payload.condition_json, sort_keys=True)
        rule.action_json = json.dumps(payload.action_json, sort_keys=True)
    else:
        rule = LearnedPairRule(
            rule_code=payload.rule_code,
            symbol=resolved_sym,
            mode=payload.mode.upper(),
            status="CANDIDATE",
            condition_json=json.dumps(payload.condition_json, sort_keys=True),
            action_json=json.dumps(payload.action_json, sort_keys=True),
            origin_loss_ids_json="[]",
            backtest_net_improvement_pct=Decimal("0.00"),
            created_at_utc=now_utc(),
        )
        db.add(rule)
        db.commit()
        db.refresh(rule)

    promoted, imp_pct, reason = forensic_learner.validate_candidate_rule_shadow(
        rule,
        db,
        min_supporting_losses=payload.min_supporting_losses,
        min_winners_preserved_pct=payload.min_winners_preserved_pct,
    )
    if rule.status not in ("LOCKED", "DEPRECATED"):
        rule.status = "LIVE" if promoted else "CANDIDATE"
    rule.backtest_net_improvement_pct = imp_pct
    db.commit()
    db.refresh(rule)

    return {
        "status": "PROMOTED" if promoted else "CANDIDATE_HELD",
        "rule_id": rule.id,
        "rule_code": rule.rule_code,
        "rule_status": rule.status,
        "improvement_pct": float(imp_pct),
        "validation_reason": reason,
        "scorecard": json.loads(rule.shadow_scorecard_json) if rule.shadow_scorecard_json else {},
    }





