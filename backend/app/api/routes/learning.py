"""Learning Engine API Routes (/api/learning/*) — AIBrain V4 Phase 3.

All endpoints are mounted behind Bearer authentication in `server.py`.
Exposes:
- GET  /api/learning/overview             — Global edge summary, honest banner, live_edge_gate status, feature counts
- GET  /api/learning/scorecards           — Strategy/pair/mode/session/regime/direction scorecards & adaptive risk multipliers
- GET  /api/learning/rules                — Rule lifecycle board (CANDIDATE/SHADOW/LIVE/DEPRECATED/LOCKED) with counterfactual CI & contradictions
- POST /api/learning/rules/{id}/status    — Manual Approve / Shadow / Lock / Deprecate / Retire override
- GET  /api/learning/blocked-outcomes     — Per-rule counterfactual summary ("Rule X blocked N setups: avoided A R, missed B R") + blocked setups list
- GET  /api/learning/runs                 — Reproducible learning_runs history log
- POST /api/learning/run-now              — Trigger deterministic learning cycle immediately (authenticated)
- GET  /api/learning/explain/{trade_id}   — "Why was this trade taken/blocked" drill-down (gate_result + arbiter_decision + rule_hits + features)
- GET  /api/learning/features/export      — Authenticated CSV export of trade_features
- POST /api/learning/edge-gate/override   — Typed confirmation ("OVERRIDE EDGE GATE") to override live_edge_gate
- GET  /api/learning/param-sets           — Versioned walk-forward param_sets
- POST /api/learning/param-sets/{id}/approve — Explicit operator approval of a SHADOW/PAPER param set
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.app.ai_brain.learning.continuous_learning import (
    generate_weekly_learning_report,
    rollback_learning_version,
    run_weekly_learning_cycle,
    update_live_performance_and_drift,
)
from backend.app.ai_brain.learning.feature_store import export_features_csv
from backend.app.ai_brain.learning.lifecycle_manager import (
    VALID_LIFECYCLE_STATUSES,
    detect_live_rule_contradictions,
)
from backend.app.ai_brain.learning.nightly_job import run_learning_cycle
from backend.app.ai_brain.learning.scorecard_engine import (
    check_live_edge_gate,
    compute_global_edge_summary,
    compute_scorecards,
    record_live_edge_gate_override,
)
from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.db.models import (
    AppSettings,
    LearnedPairRule,
    LearningRun,
    LearningVersionSnapshot,
    LivePerformance,
    ParamSet,
    TradeFeature,
    TradeLedger,
    ValidatedLesson,
)
from backend.app.db.session import get_db

router = APIRouter(prefix="/learning", tags=["AI Learning Engine"])


class RuleStatusUpdateSchema(BaseModel):
    status: str = Field(..., description="CANDIDATE, SHADOW, LIVE, DEPRECATED, LOCKED, or RETIRED")


class RunNowRequestSchema(BaseModel):
    seed: int = 42
    min_history: int = 100
    min_support: int = 30
    fdr_alpha: float = 0.10
    min_shadow_occurrences: int = 20
    use_gemini_advisor: bool = False


class EdgeGateOverrideSchema(BaseModel):
    confirmation_text: str = Field(..., description="Must be exactly 'OVERRIDE EDGE GATE'")
    approved_by: str = Field(..., min_length=1, description="Human operator identifier approving the temporary override")
    reason: str = Field(..., min_length=1, description="Operator reason for overriding live_edge_gate")
    duration_hours: int = Field(24, ge=1, le=24, description="Auto-expires after at most 24 hours")


class RollbackVersionSchema(BaseModel):
    rolled_back_by: str = Field("operator", min_length=1)


class WeeklyReportSchema(BaseModel):
    send_telegram: bool = False


def _json_load(raw: Optional[str], default: Any = None) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


@router.get("/overview")
def get_learning_overview(db: Session = Depends(get_db)):
    """Global Edge Overview panel (honest expectancy ± 95% CI, trade count, live_edge_gate status)."""
    st = db.query(AppSettings).filter_by(id=1).first()
    active_acc = st.active_account_type if st else "DEMO"
    exec_mode = st.execution_mode if st else "MONITOR"

    edge = compute_global_edge_summary(db)
    gate = check_live_edge_gate(db, account_type=active_acc, execution_mode=exec_mode)
    live_gate_preview = check_live_edge_gate(db, account_type="LIVE", execution_mode="AUTO")

    total_features = db.query(TradeFeature).count()
    taken_features = db.query(TradeFeature).filter_by(status="TAKEN").count()
    blocked_features = db.query(TradeFeature).filter_by(status="BLOCKED").count()
    resolved_cf = (
        db.query(TradeFeature)
        .filter(TradeFeature.status == "BLOCKED", TradeFeature.would_have_r.isnot(None))
        .count()
    )

    rules = db.query(LearnedPairRule).all()
    rule_counts: Dict[str, int] = {}
    for r in rules:
        rule_counts[r.status] = rule_counts.get(r.status, 0) + 1

    active_lessons = db.query(ValidatedLesson).filter_by(status="ACTIVE").count()
    last_run = db.query(LearningRun).order_by(LearningRun.started_at_utc.desc()).first()

    return {
        "edge_summary": edge,
        "live_edge_gate": {
            "enabled": bool(getattr(st, "live_edge_gate_enabled", True)) if st else True,
            "current_mode_allowed": gate["allowed"],
            "live_auto_allowed": live_gate_preview["allowed"],
            "live_auto_reason": live_gate_preview["reason"],
            "override_active": live_gate_preview.get("override_active", False),
            "override_until_utc": live_gate_preview.get("override_until_utc"),
        },
        "feature_store": {
            "total": total_features,
            "taken": taken_features,
            "blocked": blocked_features,
            "counterfactuals_resolved": resolved_cf,
        },
        "rule_counts": rule_counts,
        "active_lessons_count": active_lessons,
        "last_run": {
            "id": last_run.id,
            "status": last_run.status,
            "started_at_ist": to_ist_str(last_run.started_at_utc),
            "hypotheses_tested": last_run.hypotheses_tested,
            "counterfactuals_resolved": last_run.counterfactuals_resolved,
        } if last_run else None,
    }


@router.get("/scorecards")
def get_learning_scorecards(
    min_trades: int = Query(15, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Rolling expectancy ± 95% CI scorecards per (strategy, symbol, mode, session, regime, direction)."""
    cards = compute_scorecards(db, min_trades=min_trades)
    return {"count": len(cards), "min_trades": min_trades, "scorecards": cards}


@router.get("/rules")
def list_learning_rules(db: Session = Depends(get_db)):
    """Rule lifecycle board (CANDIDATE / SHADOW / LIVE / DEPRECATED / LOCKED / RETIRED)."""
    contradictions = detect_live_rule_contradictions(db)
    rules = db.query(LearnedPairRule).order_by(LearnedPairRule.created_at_utc.desc()).all()
    items = []
    for r in rules:
        items.append({
            "id": r.id,
            "rule_code": r.rule_code,
            "symbol": r.symbol,
            "mode": r.mode,
            "status": r.status,
            "condition": _json_load(r.condition_json, {}),
            "action": _json_load(r.action_json, {}),
            "net_r_delta": float(r.net_r_delta or 0.0),
            "winners_preserved_pct": float(r.winners_preserved_pct or 100.0),
            "shadow_occurrences": int(getattr(r, "shadow_occurrences", 0) or 0),
            "shadow_benefit_r": float(getattr(r, "shadow_benefit_r", 0.0) or 0.0),
            "shadow_ci_low": float(r.shadow_ci_low) if getattr(r, "shadow_ci_low", None) is not None else None,
            "shadow_ci_high": float(r.shadow_ci_high) if getattr(r, "shadow_ci_high", None) is not None else None,
            "fdr_q_value": float(r.fdr_q_value) if getattr(r, "fdr_q_value", None) is not None else None,
            "contradicts_rule_code": getattr(r, "contradicts_rule_code", None),
            "created_at_ist": to_ist_str(r.created_at_utc),
        })
    return {"count": len(items), "contradictions": contradictions, "rules": items}


@router.post("/rules/{rule_id}/status")
def update_rule_lifecycle_status(
    rule_id: int,
    payload: RuleStatusUpdateSchema,
    db: Session = Depends(get_db),
):
    """Manual operator override for a learned rule's lifecycle status."""
    status_u = payload.status.strip().upper()
    if status_u not in VALID_LIFECYCLE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{status_u}'. Allowed: {', '.join(VALID_LIFECYCLE_STATUSES)}",
        )
    rule = db.query(LearnedPairRule).filter_by(id=rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail=f"Learned rule #{rule_id} not found.")
    rule.status = status_u
    rule.last_scored_at_utc = now_utc()
    db.commit()
    return {"status": "SUCCESS", "rule_id": rule.id, "rule_code": rule.rule_code, "new_status": rule.status}


@router.get("/blocked-outcomes")
def get_blocked_setup_outcomes(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Per-rule counterfactual summary ('Rule X blocked N setups: avoided A R, missed B R') + recent blocked setups."""
    blocked_rows = (
        db.query(TradeFeature)
        .filter(TradeFeature.status == "BLOCKED")
        .order_by(TradeFeature.entry_time_utc.desc())
        .limit(max(limit, 300))
        .all()
    )

    by_rule: Dict[str, Dict[str, Any]] = {}
    recent: List[Dict[str, Any]] = []

    for r in blocked_rows:
        key = r.blocked_by_rule_code or r.blocked_by_gate or "UNSPECIFIED"
        agg = by_rule.setdefault(key, {
            "blocker": key,
            "blocked_count": 0,
            "resolved_count": 0,
            "avoided_loss_r": 0.0,
            "missed_win_r": 0.0,
            "net_benefit_r": 0.0,
        })
        agg["blocked_count"] += 1
        wh_r = float(r.would_have_r) if r.would_have_r is not None else None
        if wh_r is not None:
            agg["resolved_count"] += 1
            if wh_r < 0:
                agg["avoided_loss_r"] += abs(wh_r)
            elif wh_r > 0:
                agg["missed_win_r"] += wh_r
            agg["net_benefit_r"] += (-wh_r)

        if len(recent) < limit:
            recent.append({
                "feature_id": r.id,
                "symbol": r.symbol,
                "mode": r.mode,
                "direction": r.direction,
                "entry_time_ist": to_ist_str(r.entry_time_utc),
                "blocked_by_gate": r.blocked_by_gate,
                "blocked_by_rule_code": r.blocked_by_rule_code,
                "would_have_r": wh_r,
                "would_have_exit_reason": r.would_have_exit_reason,
                "session": r.session,
                "htf_consensus": r.htf_consensus,
            })

    rule_summaries = []
    for agg in by_rule.values():
        av = round(agg["avoided_loss_r"], 2)
        ms = round(agg["missed_win_r"], 2)
        net_b = round(agg["net_benefit_r"], 2)
        rule_summaries.append({
            **agg,
            "avoided_loss_r": av,
            "missed_win_r": ms,
            "net_benefit_r": net_b,
            "summary_text": (
                f"{agg['blocker']} blocked {agg['blocked_count']} setup(s) "
                f"({agg['resolved_count']} resolved): avoided {av:.2f}R, missed {ms:.2f}R (net {net_b:+.2f}R)"
            ),
        })
    rule_summaries.sort(key=lambda x: -x["blocked_count"])
    return {"rule_summaries": rule_summaries, "blocked_setups": recent}


@router.get("/runs")
def list_learning_runs(limit: int = Query(30, ge=1, le=200), db: Session = Depends(get_db)):
    """List reproducible learning run logs."""
    rows = db.query(LearningRun).order_by(LearningRun.started_at_utc.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "status": r.status,
            "started_at_ist": to_ist_str(r.started_at_utc),
            "completed_at_ist": to_ist_str(r.completed_at_utc) if r.completed_at_utc else "-",
            "total_features_count": r.total_features_count,
            "taken_count": r.taken_count,
            "blocked_count": r.blocked_count,
            "counterfactuals_resolved": r.counterfactuals_resolved,
            "hypotheses_tested": r.hypotheses_tested,
            "fdr_alpha": float(r.fdr_alpha),
            "promoted_to_shadow": _json_load(r.promoted_to_shadow_json, []),
            "promoted_to_live": _json_load(r.promoted_to_live_json, []),
            "demoted": _json_load(r.demoted_json, []),
            "over_filtering_alerts": _json_load(r.over_filtering_alerts_json, []),
            "seed": r.seed,
            "code_version": r.code_version,
            "summary": _json_load(r.summary_json, {}),
        }
        for r in rows
    ]


@router.post("/run-now")
def trigger_learning_run_now(
    payload: Optional[RunNowRequestSchema] = None,
    db: Session = Depends(get_db),
):
    """Run the deterministic Phase 3 learning cycle immediately and record a LearningRun row."""
    cfg = payload or RunNowRequestSchema()
    res = run_learning_cycle(
        db,
        seed=cfg.seed,
        min_history=cfg.min_history,
        min_support=cfg.min_support,
        fdr_alpha=cfg.fdr_alpha,
        min_shadow_occurrences=cfg.min_shadow_occurrences,
        use_gemini_advisor=cfg.use_gemini_advisor,
    )
    return res


@router.get("/explain/{item_id}")
def explain_trade_or_feature(
    item_id: int,
    kind: str = Query("auto", description="auto, feature, or trade"),
    db: Session = Depends(get_db),
):
    """'Why was this trade taken / blocked' drill-down combining gate results, arbiter decision & rules."""
    feat = None
    trade = None

    if kind in ("auto", "feature"):
        feat = db.query(TradeFeature).filter_by(id=item_id).first()
    if feat is not None and feat.trade_ledger_id:
        trade = db.query(TradeLedger).filter_by(id=feat.trade_ledger_id).first()
    if feat is None and kind in ("auto", "trade"):
        trade = db.query(TradeLedger).filter_by(id=item_id).first()
        if trade is not None:
            feat = db.query(TradeFeature).filter_by(trade_ledger_id=trade.id).first()

    if feat is None and trade is None:
        raise HTTPException(status_code=404, detail=f"No trade or feature found for ID #{item_id}.")

    return {
        "feature_id": feat.id if feat else None,
        "trade_id": trade.id if trade else (feat.trade_ledger_id if feat else None),
        "symbol": feat.symbol if feat else trade.symbol,
        "mode": feat.mode if feat else trade.mode,
        "direction": feat.direction if feat else trade.direction,
        "status": feat.status if feat else trade.status,
        "signal_source": (feat.signal_source if feat else None) or (getattr(trade, "signal_source", None) if trade else None),
        "blocked_by_gate": feat.blocked_by_gate if feat else None,
        "blocked_by_rule_code": feat.blocked_by_rule_code if feat else None,
        "shadow_rule_hits": _json_load(feat.shadow_rule_hits_json, []) if feat else [],
        "arbiter_decision": (
            _json_load(feat.arbiter_decision_json)
            if (feat and feat.arbiter_decision_json)
            else (_json_load(getattr(trade, "arbiter_decision_json", None)) if trade else None)
        ),
        "gate_result": (
            _json_load(feat.gate_result_json)
            if (feat and feat.gate_result_json)
            else (_json_load(getattr(trade, "gate_result_json", None)) if trade else None)
        ),
        "pre_entry_features": {
            "session": feat.session,
            "htf_consensus": feat.htf_consensus,
            "htf_bias_conflict": bool(feat.htf_bias_conflict),
            "regime": feat.regime,
            "spread_pct_of_sl": float(feat.spread_pct_of_sl or 0.0),
            "sl_atr_mult": float(feat.sl_atr_mult or 0.0),
            "planned_rr": float(feat.planned_rr or 0.0),
            "adr_used_pct": float(feat.adr_used_pct or 0.0),
            "dealing_range_pct": float(feat.dealing_range_pct or 50.0),
            "minutes_to_news": int(feat.minutes_to_news if feat.minutes_to_news is not None else 9999),
        } if feat else None,
        "outcome": {
            "realized_r": float(feat.realized_r) if (feat and feat.realized_r is not None) else (float(trade.r_multiple) if (trade and trade.r_multiple is not None) else None),
            "would_have_r": float(feat.would_have_r) if (feat and feat.would_have_r is not None) else None,
            "exit_reason": (feat.exit_reason or feat.would_have_exit_reason) if feat else (trade.exit_reason if trade else None),
        },
    }


@router.get("/features/export")
def export_learning_features_csv(
    symbol: Optional[str] = None,
    status: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Authenticated CSV download of trade_features."""
    csv_text = export_features_csv(db, symbol=symbol, status=status)
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="aibrain_trade_features.csv"'},
    )


@router.post("/edge-gate/override")
def override_live_edge_gate(payload: EdgeGateOverrideSchema, db: Session = Depends(get_db)):
    """Record explicit typed confirmation ('OVERRIDE EDGE GATE'), approved_by & reason (max 24h auto-expiry)."""
    ok, msg, until = record_live_edge_gate_override(
        db,
        confirmation_text=payload.confirmation_text,
        reason=payload.reason,
        approved_by=payload.approved_by,
        duration_hours=payload.duration_hours,
        require_explicit_approver=True,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {
        "status": "SUCCESS",
        "message": msg,
        "approved_by": payload.approved_by,
        "override_until_utc": until.isoformat() if until else None,
    }


@router.get("/live-performance")
def get_combination_live_performance(
    refresh: bool = Query(False),
    db: Session = Depends(get_db),
):
    """Return live_performance rollups & drift flags per active combination (V5 Phase 6)."""
    if refresh:
        return update_live_performance_and_drift(db)
    rows = db.query(LivePerformance).order_by(LivePerformance.id.desc()).limit(100).all()
    return {
        "items": [
            {
                "id": r.id,
                "combination_id": r.combination_id,
                "perf_date": r.perf_date,
                "trades": r.trades,
                "net_r": float(r.net_r),
                "net_usd": float(r.net_usd),
                "rolling_expectancy_ci_low": float(r.rolling_expectancy_ci_low),
                "drift_flag": bool(r.drift_flag),
            }
            for r in rows
        ]
    }


@router.get("/versions")
def list_learning_versions(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """List versioned weekly learning snapshots eligible for 1-click rollback."""
    rows = db.query(LearningVersionSnapshot).order_by(LearningVersionSnapshot.version_number.desc()).limit(limit).all()
    return {
        "versions": [
            {
                "id": r.id,
                "version_number": r.version_number,
                "change_type": r.change_type,
                "target_entity_type": r.target_entity_type,
                "target_entity_id": r.target_entity_id,
                "summary": r.summary,
                "previous_state": _json_load(r.previous_state_json, {}),
                "new_state": _json_load(r.new_state_json, {}),
                "applied_at_utc": r.applied_at_utc.isoformat() if r.applied_at_utc else None,
                "applied_by": r.applied_by,
                "rolled_back_at_utc": r.rolled_back_at_utc.isoformat() if r.rolled_back_at_utc else None,
                "rolled_back_by": r.rolled_back_by,
            }
            for r in rows
        ]
    }


@router.post("/versions/{snapshot_id}/rollback")
def rollback_version_endpoint(
    snapshot_id: int,
    payload: Optional[RollbackVersionSchema] = None,
    db: Session = Depends(get_db),
):
    """1-click rollback restoring the exact previous state captured in LearningVersionSnapshot."""
    actor = payload.rolled_back_by if payload else "operator"
    try:
        return rollback_learning_version(db, snapshot_id=snapshot_id, rolled_back_by=actor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/weekly-report")
def generate_weekly_report_endpoint(
    payload: Optional[WeeklyReportSchema] = None,
    db: Session = Depends(get_db),
):
    """Generate (and optionally send to Telegram) the plain-language weekly learning report."""
    send_tg = bool(payload.send_telegram) if payload else False
    return generate_weekly_learning_report(db, send_telegram=send_tg)


@router.post("/weekly-run")
def trigger_weekly_learning_run(
    payload: Optional[WeeklyReportSchema] = None,
    db: Session = Depends(get_db),
):
    """Execute the weekly deep learning cycle (drift rollup, harmful rule retirement, weekly report)."""
    send_tg = bool(payload.send_telegram) if payload else False
    return run_weekly_learning_cycle(db, send_telegram=send_tg)


@router.get("/param-sets")
def list_param_sets(symbol: Optional[str] = None, db: Session = Depends(get_db)):
    """List walk-forward optimized parameter sets (SHADOW/PAPER/APPROVED/REJECTED)."""
    q = db.query(ParamSet)
    if symbol:
        q = q.filter(ParamSet.symbol == symbol)
    rows = q.order_by(ParamSet.created_at_utc.desc()).limit(50).all()
    return [
        {
            "id": p.id,
            "symbol": p.symbol,
            "mode": p.mode,
            "version": p.version,
            "status": p.status,
            "params": _json_load(p.params_json, {}),
            "train_expectancy_r": float(p.train_expectancy_r),
            "oos_expectancy_r": float(p.oos_expectancy_r),
            "stability_score": float(p.stability_score),
            "sample_trades": p.sample_trades,
            "approved_by": p.approved_by,
            "created_at_ist": to_ist_str(p.created_at_utc),
        }
        for p in rows
    ]


@router.post("/param-sets/{param_set_id}/approve")
def approve_param_set(param_set_id: int, db: Session = Depends(get_db)):
    """Explicit operator approval promoting a SHADOW/PAPER ParamSet to APPROVED."""
    ps = db.query(ParamSet).filter_by(id=param_set_id).first()
    if not ps:
        raise HTTPException(status_code=404, detail=f"ParamSet #{param_set_id} not found.")
    # Supersede any prior APPROVED set for same (symbol, mode)
    for old in db.query(ParamSet).filter_by(symbol=ps.symbol, mode=ps.mode, status="APPROVED").all():
        old.status = "SUPERSEDED"
    ps.status = "APPROVED"
    ps.approved_by = "OPERATOR"
    ps.approved_at_utc = now_utc()
    db.commit()
    return {"status": "SUCCESS", "param_set_id": ps.id, "symbol": ps.symbol, "mode": ps.mode, "new_status": ps.status}
