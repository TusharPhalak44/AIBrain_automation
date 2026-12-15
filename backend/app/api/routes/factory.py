"""Strategy Factory & Results Leaderboard API Routes (AIBrain V5 Module D / Phase 4).

Endpoints (all require Bearer API_AUTH_TOKEN):
  - GET  /api/factory/leaderboard                 Filter by symbol, signal_tf, session_window, status; ranked by score
  - GET  /api/factory/combinations/{combo_id}     Combination details, append-only results, lifecycle & Parquet OOS curve
  - GET  /api/factory/runs                        Audit log of factory runs (n_trials, cumulative trials, holdout_access_log)
  - POST /api/factory/combinations/{combo_id}/retire   Append RETIRED lifecycle entry
  - POST /api/factory/combinations/{combo_id}/promote  Phase 4 safety lock: rejects promoting past BACKTEST_PASSED (409)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
import pyarrow.parquet as pq
from sqlalchemy import desc
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
)
from backend.app.db.session import get_db
from backend.app.strategy_factory.factory import FACTORY_MAX_STATUS
from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES, cap_profit_factor
from backend.app.strategy_factory.promotion_manager import (
    InvalidStageTransitionError,
    ManualApprovalRequiredError,
    PromotionCriteriaNotMetError,
    promotion_manager,
)

router = APIRouter(prefix="/factory", tags=["Strategy Factory"])


class RetireRequest(BaseModel):
    reason: str = "Retired by operator from Strategy Leaderboard"


class PromoteRequest(BaseModel):
    target_status: str = "SHADOW"
    approved_by: Optional[str] = None
    manual_approval: bool = False
    confirmation_text: Optional[str] = None
    reason: Optional[str] = None


def _latest_lifecycle_map(db: Session, combo_ids: List[int]) -> Dict[int, CombinationLifecycle]:
    if not combo_ids:
        return {}
    rows = (
        db.query(CombinationLifecycle)
        .filter(CombinationLifecycle.combination_id.in_(combo_ids))
        .order_by(CombinationLifecycle.id.desc())
        .all()
    )
    out: Dict[int, CombinationLifecycle] = {}
    for r in rows:
        if r.combination_id not in out:
            out[r.combination_id] = r
    return out


def _serialize_result(r: Optional[FactoryBacktestResult]) -> Optional[Dict[str, Any]]:
    if r is None:
        return None
    return {
        "id": r.id,
        "run_id": r.run_id,
        "window_type": r.window_type,
        "period_start_utc": r.period_start_utc.isoformat() if r.period_start_utc else None,
        "period_end_utc": r.period_end_utc.isoformat() if r.period_end_utc else None,
        "trades": r.trades,
        "win_rate": float(r.win_rate),
        "avg_win_r": float(r.avg_win_r),
        "avg_loss_r": float(r.avg_loss_r),
        "expectancy_r": float(r.expectancy_r),
        "expectancy_ci_low": float(r.expectancy_ci_low),
        "expectancy_ci_high": float(r.expectancy_ci_high),
        "profit_factor": cap_profit_factor(r.profit_factor),
        "sharpe": float(r.sharpe),
        "sortino": float(r.sortino),
        "deflated_sharpe": float(r.deflated_sharpe),
        "max_dd_r": float(r.max_dd_r),
        "max_dd_pct": float(r.max_dd_pct),
        "max_consecutive_losses": r.max_consecutive_losses,
        "time_under_water_bars": r.time_under_water_bars,
        "avg_holding_minutes": float(r.avg_holding_minutes),
        "mc_dd95_r": float(r.mc_dd95_r),
        "cost_share": float(r.cost_share),
        "net_pnl_usd": float(r.net_pnl_usd),
        "fdr_q": float(r.fdr_q),
        "score": float(r.score),
        "passed": bool(r.passed),
        "fail_reasons": json.loads(r.fail_reasons_json or "[]"),
        "equity_curve_ref": r.equity_curve_ref,
        "created_at_utc": r.created_at_utc.isoformat() if r.created_at_utc else None,
    }


def _load_equity_curve_points(ref_path: Optional[str], max_points: int = 200) -> List[Dict[str, Any]]:
    if not ref_path:
        return []
    p = Path(ref_path)
    if not p.exists():
        return []
    try:
        df = pq.read_table(p).to_pandas()
        if df.empty:
            return []
        if len(df) > max_points:
            step = max(1, len(df) // max_points)
            df = df.iloc[::step]
        return [
            {
                "time": str(row.get("time", "")),
                "equity": float(row.get("equity", 0.0)),
                "cum_r": float(row.get("cum_r", 0.0)),
            }
            for _, row in df.iterrows()
        ]
    except Exception:
        return []


@router.get("/leaderboard")
def get_factory_leaderboard(
    symbol: Optional[str] = Query(None),
    signal_tf: Optional[str] = Query(None),
    session_window: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Return Strategy Factory combinations ranked strictly by composite `score` (never raw P&L)."""
    q = db.query(Combination)
    if symbol:
        q = q.filter(Combination.symbol == symbol.upper())
    if signal_tf:
        q = q.filter(Combination.signal_tf == signal_tf.upper())
    if session_window:
        q = q.filter(Combination.session_window == session_window.upper())
    combos = q.all()
    if not combos:
        return {"items": [], "total": 0, "max_factory_status": FACTORY_MAX_STATUS}

    combo_ids = [c.id for c in combos]
    lc_map = _latest_lifecycle_map(db, combo_ids)

    # Latest result per (combination_id, window_type)
    all_res = (
        db.query(FactoryBacktestResult)
        .filter(FactoryBacktestResult.combination_id.in_(combo_ids))
        .order_by(FactoryBacktestResult.id.desc())
        .all()
    )
    by_combo_win: Dict[int, Dict[str, FactoryBacktestResult]] = {}
    for r in all_res:
        d = by_combo_win.setdefault(r.combination_id, {})
        if r.window_type not in d:
            d[r.window_type] = r

    items: List[Dict[str, Any]] = []
    for c in combos:
        lc = lc_map.get(c.id)
        cur_status = lc.status if lc else "CANDIDATE"
        if status and cur_status.upper() != status.upper():
            continue
        win_map = by_combo_win.get(c.id, {})
        wf = win_map.get("WF_OOS")
        stress = win_map.get("STRESS")
        holdout = win_map.get("HOLDOUT")
        is_res = win_map.get("IS")
        evidence_trades = max(int(is_res.trades) if is_res else 0, int(wf.trades) if wf else 0)
        insufficient_evidence = evidence_trades < MIN_EVIDENCE_TRADES
        score = float(wf.score) if (wf and not insufficient_evidence) else -999.0

        items.append(
            {
                "combination_id": c.id,
                "combo_hash": c.combo_hash,
                "strategy_id": c.strategy_id,
                "symbol": c.symbol,
                "signal_tf": c.signal_tf,
                "trigger_tf": c.trigger_tf,
                "htf_filter": c.htf_filter,
                "session_window": c.session_window,
                "status": cur_status,
                "status_reason": lc.reason if lc else None,
                "approved_by": lc.approved_by if lc else None,
                "approved_at_utc": lc.approved_at_utc.isoformat() if (lc and lc.approved_at_utc) else None,
                "score": score,
                "evidence_trades": evidence_trades,
                "insufficient_evidence": insufficient_evidence,
                "evidence_status": "INSUFFICIENT_EVIDENCE" if insufficient_evidence else "SUFFICIENT",
                "can_promote": (not insufficient_evidence) and cur_status in (
                    "BACKTEST_PASSED",
                    "VALIDATED",
                    "SHADOW",
                    "DEMO",
                    "LIVE_SMALL",
                    "PROBATION",
                ),
                "is_active_live": cur_status in ("LIVE", "LIVE_SMALL"),
                "rank": None,
                "params": json.loads(c.params_json or "{}"),
                "exit_profile": json.loads(c.exit_profile_json or "{}"),
                "is_result": _serialize_result(is_res),
                "wf_oos_result": _serialize_result(wf),
                "stress_result": _serialize_result(stress),
                "holdout_result": _serialize_result(holdout),
                "oos_curve_preview": _load_equity_curve_points(wf.equity_curve_ref if wf else None, max_points=60),
            }
        )

    # Rank strictly by composite score descending; <100-trade combos are NEVER ranked
    items.sort(key=lambda x: (1 if x["insufficient_evidence"] else 0, -x["score"]))
    rank_counter = 0
    for it in items:
        if not it["insufficient_evidence"]:
            rank_counter += 1
            it["rank"] = rank_counter
        else:
            it["rank"] = None
    return {
        "items": items[:limit],
        "total": len(items),
        "max_factory_status": FACTORY_MAX_STATUS,
    }


@router.get("/combinations/{combination_id}")
def get_combination_detail(combination_id: int, db: Session = Depends(get_db)) -> Dict[str, Any]:
    combo = db.query(Combination).filter(Combination.id == combination_id).first()
    if not combo:
        raise HTTPException(status_code=404, detail="Combination not found.")

    results = (
        db.query(FactoryBacktestResult)
        .filter(FactoryBacktestResult.combination_id == combination_id)
        .order_by(desc(FactoryBacktestResult.id))
        .all()
    )
    lifecycle = (
        db.query(CombinationLifecycle)
        .filter(CombinationLifecycle.combination_id == combination_id)
        .order_by(desc(CombinationLifecycle.id))
        .all()
    )
    latest_wf = next((r for r in results if r.window_type == "WF_OOS"), None)
    return {
        "combination_id": combo.id,
        "combo_hash": combo.combo_hash,
        "strategy_id": combo.strategy_id,
        "symbol": combo.symbol,
        "signal_tf": combo.signal_tf,
        "trigger_tf": combo.trigger_tf,
        "htf_filter": combo.htf_filter,
        "session_window": combo.session_window,
        "params": json.loads(combo.params_json or "{}"),
        "entry_rule": json.loads(combo.entry_rule_json or "{}"),
        "sl_rule": json.loads(combo.sl_rule_json or "{}"),
        "tp_rule": json.loads(combo.tp_rule_json or "{}"),
        "exit_profile": json.loads(combo.exit_profile_json or "{}"),
        "status": lifecycle[0].status if lifecycle else "CANDIDATE",
        "results": [_serialize_result(r) for r in results],
        "lifecycle_history": [
            {
                "id": l.id,
                "status": l.status,
                "status_since_utc": l.status_since_utc.isoformat() if l.status_since_utc else None,
                "reason": l.reason,
                "approved_by": l.approved_by,
                "approved_at_utc": l.approved_at_utc.isoformat() if l.approved_at_utc else None,
            }
            for l in lifecycle
        ],
        "oos_equity_curve": _load_equity_curve_points(latest_wf.equity_curve_ref if latest_wf else None, max_points=300),
    }


@router.get("/runs")
def list_factory_runs(
    limit: int = Query(30, ge=1, le=200),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    rows = db.query(FactoryRun).order_by(desc(FactoryRun.id)).limit(limit).all()
    return {
        "runs": [
            {
                "id": r.id,
                "strategy_family": r.strategy_family,
                "symbol": r.symbol,
                "timeframe": r.timeframe,
                "started_at_utc": r.started_at_utc.isoformat() if r.started_at_utc else None,
                "finished_at_utc": r.finished_at_utc.isoformat() if r.finished_at_utc else None,
                "data_version": r.data_version,
                "code_version_git_sha": r.code_version_git_sha,
                "n_trials": r.n_trials,
                "total_trials_cumulative": r.total_trials_cumulative,
                "gate_summary": json.loads(r.gate_summary_json or "{}"),
                "holdout_access_log": json.loads(r.holdout_access_log_json or "[]"),
                "status": r.status,
            }
            for r in rows
        ]
    }


@router.post("/combinations/{combination_id}/retire")
def retire_combination(
    combination_id: int,
    req: RetireRequest,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    combo = db.query(Combination).filter(Combination.id == combination_id).first()
    if not combo:
        raise HTTPException(status_code=404, detail="Combination not found.")
    lc = CombinationLifecycle(
        combination_id=combo.id,
        status="RETIRED",
        status_since_utc=now_utc(),
        reason=req.reason,
        approved_by="operator",
    )
    db.add(lc)
    db.commit()
    return {"combination_id": combo.id, "status": "RETIRED", "reason": req.reason}


@router.get("/combinations/{combination_id}/eligibility")
def get_combination_eligibility(combination_id: int, db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Return full Phase 5 promotion eligibility, blockers, and demotion status for a combination."""
    try:
        return promotion_manager.evaluate_combination_eligibility(db, combination_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/lifecycle/evaluate")
def evaluate_all_combination_lifecycles(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Run automatic demotion checks (PROBATION/RETIRED) and surface manual promotion proposals.
    Demotion is automatic; promotion NEVER is.
    """
    return promotion_manager.auto_evaluate_lifecycle(db)


@router.post("/combinations/{combination_id}/promote")
def promote_combination_manual(
    combination_id: int,
    req: PromoteRequest,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Phase 5 manual promotion endpoint.

    Enforces:
      - Step-by-step path: BACKTEST_PASSED -> SHADOW -> DEMO -> LIVE_SMALL -> LIVE.
      - SHADOW -> DEMO: >= 14 days AND >= 30 resolved shadow signals within OOS CI.
      - DEMO -> LIVE_SMALL: >= 30 DEMO trades within OOS 95% CI + manual approval + typed phrase.
      - LIVE_SMALL -> LIVE: >= 50 LIVE_SMALL trades within OOS 95% CI + manual approval + typed phrase.
      - No automated caller or missing manual_approval may ever promote.
    """
    combo = db.query(Combination).filter(Combination.id == combination_id).first()
    if not combo:
        raise HTTPException(status_code=404, detail="Combination not found.")
    # Hard safety gate: strategies with <100 backtest trades show INSUFFICIENT EVIDENCE and cannot be promoted
    bt_rows = (
        db.query(FactoryBacktestResult)
        .filter(
            FactoryBacktestResult.combination_id == combination_id,
            FactoryBacktestResult.window_type.in_(["IS", "WF_OOS"]),
        )
        .all()
    )
    max_ev_trades = max((int(r.trades or 0) for r in bt_rows), default=0)
    if max_ev_trades < MIN_EVIDENCE_TRADES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"INSUFFICIENT_EVIDENCE: Combination #{combination_id} has only {max_ev_trades} trades "
                f"(minimum {MIN_EVIDENCE_TRADES} required before ranking or promotion)."
            ),
        )
    try:
        return promotion_manager.promote_combination(
            db,
            combination_id=combination_id,
            target_status=req.target_status,
            approved_by=req.approved_by,
            manual_approval=req.manual_approval,
            confirmation_text=req.confirmation_text,
            reason=req.reason,
            caller="operator_api",
        )
    except ManualApprovalRequiredError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (PromotionCriteriaNotMetError, InvalidStageTransitionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
