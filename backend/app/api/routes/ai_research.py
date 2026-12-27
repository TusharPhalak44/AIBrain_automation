"""AI Strategy Lab — Autonomous Research Loop, Review Queue, Heatmap & Operator Rules API Routes.

All routes require Bearer API_AUTH_TOKEN.
Built strictly on top of Phase 4 `StrategyFactory`, Phase 5 `PromotionManager`, and Phase 6 learning.
No AI endpoint may ever create a `LIVE` or `LIVE_SMALL` stage.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.db.models import (
    AppSettings,
    AIInventedSetup,
    AIStrategyProposal,
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
    LearnedPairRule,
    OperatorRule,
    StrategyWallet,
)
from backend.app.db.session import get_db
from backend.app.execution.strategy_adapters import list_strategies
from backend.app.strategy_factory.breakout_retest import RESEARCH_FOCUSES
from backend.app.strategy_factory.factory import FACTORY_MAX_STATUS
from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES, cap_profit_factor
from backend.app.strategy_factory.setup_dsl import describe_dsl_plain_english, normalize_dsl_setup
from backend.app.strategy_factory.research_scheduler import (
    ai_research_scheduler,
    auto_expire_stale_pending_proposals,
    execute_proposal_in_factory,
    generate_daily_research_digest,
    get_daily_llm_error_stats,
    get_daily_research_tokens_used,
    get_daily_trials_used,
    get_dq_blocked_pairs,
    get_global_trials_total,
    get_or_create_research_config,
    get_research_lock_status,
    parse_config_lists,
    run_weekly_sunday_backfill,
    send_daily_research_digest,
)
from backend.app.strategy_factory.strategy_generator import (
    build_pair_setup_heatmap,
    compute_factory_fail_reason_histogram,
    compute_model_pass_rates,
    parse_operator_rule_matcher,
    test_operator_rule_against_proposals,
)
from backend.app.ai_brain.usage_tracker import get_daily_llm_usage

router = APIRouter(prefix="/ai-research", tags=["AI Strategy Lab"])


class ResearchConfigUpdateSchema(BaseModel):
    daily_trial_budget: Optional[int] = Field(None, ge=1, le=500)
    daily_token_budget: Optional[int] = Field(None, ge=1000, le=5000000)
    new_setup_budget_pct: Optional[int] = Field(None, ge=0, le=100)
    auto_test_proposals: Optional[bool] = None
    allow_cross_asset_setups: Optional[bool] = None
    enabled_pairs: Optional[List[str]] = None
    enabled_setups: Optional[List[str]] = None
    timeframes: Optional[List[str]] = None
    research_focus: Optional[str] = Field(None, description="ALL | BREAKOUT_RETEST")
    auto_demo_enabled: Optional[bool] = None
    cycle_interval_sec: Optional[int] = Field(None, ge=15, le=3600)


class ResearchStepSchema(BaseModel):
    auto_execute: Optional[bool] = None
    cycle_mode: Optional[str] = Field(None, description="AUTO | NEW_SETUP | TUNE")
    override_spec: Optional[Dict[str, Any]] = None
    override_dsl: Optional[Dict[str, Any]] = None


class InventedSetupDecisionSchema(BaseModel):
    action: str = Field(..., description="KEEP | BAN")
    reason: Optional[str] = None
    decided_by: str = "operator"


class OperatorRuleCreateSchema(BaseModel):
    rule_text: str = Field(..., min_length=3, max_length=1000)
    rule_type: str = Field("DONT", description="DO or DONT")
    scope_pair: str = Field("ALL", description="ALL or symbol e.g. GOLD#")
    scope_setup: str = Field("ALL", description="ALL or strategy/setup id")
    scope_session: str = Field("ALL", description="ALL, ASIA, LONDON, NY, or LONDON_NY_OVERLAP")
    matcher: Optional[Dict[str, Any]] = None
    created_by: str = Field("operator")
    active: bool = True
    confirmed: bool = Field(
        False,
        description="Must be explicitly confirmed by operator after inspecting parsed matcher_json to become active",
    )


class OperatorRuleConfirmSchema(BaseModel):
    confirmed_by: str = Field("operator")
    matcher: Optional[Dict[str, Any]] = None


class OperatorRuleTestSchema(BaseModel):
    rule_id: Optional[int] = None
    rule_text: Optional[str] = None
    rule_type: str = Field("DONT")
    scope_pair: str = Field("ALL")
    scope_setup: str = Field("ALL")
    scope_session: str = Field("ALL")
    matcher: Optional[Dict[str, Any]] = None
    limit: int = Field(200, ge=1, le=500)


class DailyDigestSendSchema(BaseModel):
    force: bool = False


class OperatorRuleUpdateSchema(BaseModel):
    rule_text: Optional[str] = None
    rule_type: Optional[str] = None
    scope_pair: Optional[str] = None
    scope_setup: Optional[str] = None
    scope_session: Optional[str] = None
    matcher: Optional[Dict[str, Any]] = None
    active: Optional[bool] = None


class ProposalReviewSchema(BaseModel):
    action: str = Field(..., description="APPROVE or REJECT")
    reason: Optional[str] = None
    reviewed_by: str = Field("operator")
    add_rule: Optional[OperatorRuleCreateSchema] = None


def _serialize_rule(r: OperatorRule) -> Dict[str, Any]:
    parsed = (
        json.loads(r.matcher_json)
        if r.matcher_json
        else parse_operator_rule_matcher(
            rule_text=r.rule_text,
            rule_type=r.rule_type,
            scope_pair=r.scope_pair,
            scope_setup=r.scope_setup,
            scope_session=r.scope_session,
        )
    )
    return {
        "id": r.id,
        "rule_text": r.rule_text,
        "rule_type": r.rule_type,
        "scope_pair": r.scope_pair,
        "scope_setup": r.scope_setup,
        "scope_session": r.scope_session,
        "matcher": parsed,
        "matcher_json": parsed,
        "created_by": r.created_by,
        "active": bool(r.active),
        "confirmed": r.confirmed_at_utc is not None,
        "confirmed_by": r.confirmed_by,
        "confirmed_at_utc": r.confirmed_at_utc.isoformat() if r.confirmed_at_utc else None,
        "created_at_utc": r.created_at_utc.isoformat() if r.created_at_utc else None,
        "created_at_ist": to_ist_str(r.created_at_utc) if r.created_at_utc else None,
    }


def _serialize_proposal(
    p: AIStrategyProposal,
    *,
    combo_lc_map: Dict[int, str],
    combo_wf_map: Dict[int, FactoryBacktestResult],
    combo_is_map: Dict[int, FactoryBacktestResult],
) -> Dict[str, Any]:
    spec_dict: Dict[str, Any] = {}
    try:
        spec_dict = json.loads(p.spec_json or "{}")
    except Exception:
        spec_dict = {}

    wf = combo_wf_map.get(p.combination_id) if p.combination_id else None
    is_r = combo_is_map.get(p.combination_id) if p.combination_id else None
    lc_stage = combo_lc_map.get(p.combination_id) if p.combination_id else None
    is_trades = int(is_r.trades or 0) if is_r else 0
    oos_trades = int(wf.trades or 0) if wf else 0
    ev_trades = max(oos_trades, is_trades)
    insuff = ev_trades < MIN_EVIDENCE_TRADES

    # Always pull trades, expectancy and profit_factor strictly from the SAME window
    src = wf if (wf is not None and oos_trades > 0) else (is_r if (is_r is not None and is_trades > 0) else (wf or is_r))
    src_win = "WF_OOS" if (src is wf and wf is not None) else ("IS" if src is is_r and is_r is not None else None)

    metrics_block = None
    if src is not None:
        metrics_block = {
            "trades": int(src.trades or 0),
            "is_trades": is_trades,
            "oos_trades": oos_trades,
            "metrics_window": src_win,
            "expectancy_r": float(src.expectancy_r or 0.0),
            "profit_factor": cap_profit_factor(src.profit_factor),
            "sharpe": float(src.sharpe or 0.0),
            "deflated_sharpe": float(src.deflated_sharpe or 0.0),
            "fdr_q": float(src.fdr_q or 1.0),
            "max_dd_r": float(src.max_dd_r or 0.0),
            "score": float(src.score or -999.0) if not insuff else -999.0,
            "passed": bool(src.passed),
            "fail_reasons": json.loads(src.fail_reasons_json or "[]"),
            "insufficient_evidence": insuff,
            "evidence_status": "INSUFFICIENT_EVIDENCE" if insuff else "SUFFICIENT",
        }

    raw_src = str(p.created_by or "").upper()
    if raw_src == "LLM_NEW_SETUP":
        source = "LLM_NEW_SETUP"
    elif raw_src == "LLM":
        source = "LLM"
    elif raw_src in ("OPERATOR", "OPERATOR_MANUAL"):
        source = "OPERATOR"
    elif raw_src == "SYSTEM_DATA_GATE":
        source = "DATA_GATE"
    elif "systematic coverage exploration" in str(p.rationale or "").lower() or raw_src in ("TEMPLATE", "AI_RESEARCH_LOOP"):
        source = "TEMPLATE"
    else:
        source = raw_src or "TEMPLATE"

    non_approvable_statuses = {
        "REJECTED",
        "INSUFFICIENT_HISTORY",
        "INSUFFICIENT_DATA",
        "BLOCKED_NO_DATA",
        "DQ_BLOCKED",
        "FAILED",
        "LLM_ERROR",
    }
    can_approve = (
        str(p.status or "").upper() not in non_approvable_statuses
        and str(p.operator_review_status or "").upper() not in ("REJECTED", "BLOCKED_NO_DATA", "AUTO_EXPIRED")
        and (lc_stage or "") not in ("REJECTED", "INSUFFICIENT_DATA", "RETIRED")
        and not (str(p.status or "").upper() == "TESTED" and insuff)
    )

    return {
        "id": p.id,
        "proposal_hash": p.proposal_hash,
        "parent_id": p.parent_id,
        "symbol": p.symbol,
        "timeframe": p.timeframe,
        "setup_type": p.setup_type,
        "strategy_id": p.strategy_id,
        "spec": spec_dict,
        "has_custom_python": bool(p.custom_python_code),
        "rationale": p.rationale,
        "selection_reason": p.selection_reason,
        "status": p.status,
        "filter_reason": p.filter_reason,
        "operator_review_status": p.operator_review_status,
        "operator_review_reason": p.operator_review_reason,
        "reviewed_by": p.reviewed_by,
        "reviewed_at_utc": p.reviewed_at_utc.isoformat() if p.reviewed_at_utc else None,
        "factory_run_id": p.factory_run_id,
        "combination_id": p.combination_id,
        "lifecycle_stage": lc_stage,
        "is_active_live": lc_stage in ("LIVE", "LIVE_SMALL"),
        "can_approve": can_approve,
        "can_send_to_shadow": (
            p.combination_id is not None
            and (not insuff)
            and lc_stage in ("BACKTEST_PASSED", "VALIDATED")
        ),
        "metrics": metrics_block,
        "source": source,
        "llm_model": getattr(p, "llm_model", None) or source,
        "created_by": p.created_by,
        "created_at_utc": p.created_at_utc.isoformat() if p.created_at_utc else None,
        "created_at_ist": to_ist_str(p.created_at_utc) if p.created_at_utc else None,
    }


@router.get("/status")
def get_ai_research_status(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Return autonomous AI Strategy Lab state, daily budget, global trials, and pair x setup heatmap."""
    auto_expire_stale_pending_proposals(db)
    cfg = get_or_create_research_config(db)
    pairs, setups, timeframes = parse_config_lists(cfg)
    allow_cross = bool(getattr(cfg, "allow_cross_asset_setups", False))
    daily_used = get_daily_trials_used(db)
    budget = max(1, int(cfg.daily_trial_budget or 50))
    heatmap = build_pair_setup_heatmap(db, pairs=pairs, setups=setups, allow_cross_asset=allow_cross)
    pending_review = (
        db.query(AIStrategyProposal)
        .filter(
            AIStrategyProposal.operator_review_status == "PENDING",
            AIStrategyProposal.status.in_(["PROPOSED", "TESTED"]),
        )
        .count()
    )
    active_rules_count = db.query(OperatorRule).filter(OperatorRule.active == True).count()  # noqa: E712
    total_operator_rules_count = db.query(OperatorRule).count()
    inactive_rules_count = max(0, total_operator_rules_count - active_rules_count)
    live_gate_rules_count = db.query(LearnedPairRule).filter(LearnedPairRule.status == "LIVE").count()

    available_setups = [
        {"id": s["id"], "params_schema": s.get("params_schema", {})}
        for s in list_strategies()
        if s["id"] != "gemini_pre_trigger_v1"
    ]

    llm_usage = get_daily_llm_usage(db)
    tok_budget = max(1000, int(getattr(cfg, "daily_token_budget", 100000) or 100000))
    tok_used = get_daily_research_tokens_used(db)

    return {
        "is_running": bool(cfg.is_running),
        "daily_trial_budget": budget,
        "daily_token_budget": tok_budget,
        "daily_tokens_used": tok_used,
        "daily_tokens_remaining": max(0, tok_budget - tok_used),
        "new_setup_budget_pct": int(getattr(cfg, "new_setup_budget_pct", 30) if getattr(cfg, "new_setup_budget_pct", None) is not None else 30),
        "daily_trials_used": daily_used,
        "daily_trials_remaining": max(0, budget - daily_used),
        "global_trials_total": get_global_trials_total(db),
        "auto_test_proposals": bool(cfg.auto_test_proposals),
        "allow_cross_asset_setups": allow_cross,
        "cycle_interval_sec": int(cfg.cycle_interval_sec or 300),
        "research_focus": str(cfg.research_focus or "ALL"),
        "auto_demo_enabled": bool(cfg.auto_demo_enabled),
        "active_account_type": str(getattr(db.query(AppSettings).filter_by(id=1).first(), "active_account_type", None) or "DEMO").upper(),
        "enabled_pairs": pairs,
        "enabled_setups": setups,
        "timeframes": timeframes,
        "available_setups": available_setups,
        "pending_review_count": pending_review,
        "active_rules_count": active_rules_count,
        "inactive_rules_count": inactive_rules_count,
        "total_operator_rules_count": total_operator_rules_count,
        "live_gate_rules_count": live_gate_rules_count,
        "max_ai_stage": FACTORY_MAX_STATUS,
        "last_cycle_at_utc": cfg.last_cycle_at_utc.isoformat() if cfg.last_cycle_at_utc else None,
        "last_cycle_at_ist": to_ist_str(cfg.last_cycle_at_utc) if cfg.last_cycle_at_utc else None,
        "last_cycle_summary": cfg.last_cycle_summary,
        "llm_usage": get_daily_llm_usage(db),
        "llm_error_stats": get_daily_llm_error_stats(db),
        "llm_backoff": {
            "consecutive_failures": int(getattr(cfg, "llm_consecutive_failures", 0) or 0),
            "backoff_until_utc": cfg.llm_backoff_until_utc.isoformat() if getattr(cfg, "llm_backoff_until_utc", None) else None,
            "last_error": getattr(cfg, "llm_last_error", None),
        },
        "daily_digest_hour_utc": int(getattr(cfg, "daily_digest_hour_utc", 21) or 21),
        "last_digest_sent_date_utc": getattr(cfg, "last_digest_sent_date_utc", None),
        "last_weekly_backfill_date_utc": getattr(cfg, "last_weekly_backfill_date_utc", None),
        "dq_blocked_pairs": get_dq_blocked_pairs(cfg),
        "single_flight_lock": get_research_lock_status(db),
        "model_stats": compute_model_pass_rates(db),
        "fail_reason_histogram": compute_factory_fail_reason_histogram(db),
        "heatmap": heatmap,
    }


@router.get("/markets")
def get_research_markets(db: Session = Depends(get_db)) -> List[Dict[str, Any]]:
    """Test progress and latest result for each researched market, and whether that market can trade at all."""
    from backend.app.api.routes.ai_brain import pair_scan_state
    from backend.app.db.models import StrategyResearchLog, StrategyWallet, TradingPairBot

    pairs, _, _ = parse_config_lists(get_or_create_research_config(db))
    bots = {str(b.symbol).upper(): b for b in db.query(TradingPairBot).all()}
    tested = StrategyResearchLog.verdict.in_(("PASS", "PROBATION", "FAIL", "NO_SIGNALS"))
    out = []
    for sym in pairs:
        rows = db.query(StrategyResearchLog).filter(StrategyResearchLog.pair == sym, tested)
        last = rows.order_by(StrategyResearchLog.ts.desc(), StrategyResearchLog.id.desc()).first()
        bot = bots.get(str(sym).upper())
        state = pair_scan_state(bot) if bot is not None else {"can_scan": False, "scan_note": "Not set up for trading"}
        out.append(
            {
                "symbol": sym,
                "tested": rows.count(),
                "kept": db.query(StrategyWallet)
                .filter(StrategyWallet.symbol == sym, StrategyWallet.status != "RETIRED")
                .count(),
                "last_verdict": last.verdict if last else None,
                "last_pf": float(last.pf) if last else None,
                "last_trades": int(last.trades) if last else None,
                "last_tested_ist": to_ist_str(last.ts) if last else None,
                **state,
            }
        )
    return out


@router.put("/config")
@router.post("/config")
def update_ai_research_config(payload: ResearchConfigUpdateSchema, db: Session = Depends(get_db)) -> Dict[str, Any]:
    cfg = get_or_create_research_config(db)
    if payload.daily_trial_budget is not None:
        cfg.daily_trial_budget = max(1, min(500, int(payload.daily_trial_budget)))
    if payload.daily_token_budget is not None:
        cfg.daily_token_budget = max(1000, min(5000000, int(payload.daily_token_budget)))
    if payload.new_setup_budget_pct is not None:
        cfg.new_setup_budget_pct = max(0, min(100, int(payload.new_setup_budget_pct)))
    if payload.auto_test_proposals is not None:
        cfg.auto_test_proposals = bool(payload.auto_test_proposals)
    if payload.allow_cross_asset_setups is not None:
        cfg.allow_cross_asset_setups = bool(payload.allow_cross_asset_setups)
    if payload.research_focus is not None:
        focus = payload.research_focus.strip().upper()
        if focus not in RESEARCH_FOCUSES:
            raise HTTPException(status_code=422, detail=f"research_focus must be one of {list(RESEARCH_FOCUSES)}.")
        cfg.research_focus = focus
    if payload.auto_demo_enabled is not None:
        cfg.auto_demo_enabled = bool(payload.auto_demo_enabled)
    if payload.enabled_pairs is not None and len(payload.enabled_pairs) > 0:
        cfg.enabled_pairs_json = json.dumps([str(p).strip().upper() for p in payload.enabled_pairs if str(p).strip()])
    if payload.enabled_setups is not None and len(payload.enabled_setups) > 0:
        cfg.enabled_setups_json = json.dumps([str(s).strip() for s in payload.enabled_setups if str(s).strip()])
    if payload.timeframes is not None and len(payload.timeframes) > 0:
        cfg.timeframes_json = json.dumps([str(t).strip().upper() for t in payload.timeframes if str(t).strip()])
    if payload.cycle_interval_sec is not None:
        cfg.cycle_interval_sec = max(15, min(3600, int(payload.cycle_interval_sec)))
    cfg.updated_at_utc = now_utc()
    db.commit()
    return {"status": "SUCCESS", "state": get_ai_research_status(db)}


@router.post("/start")
def start_ai_research_loop(db: Session = Depends(get_db)) -> Dict[str, Any]:
    cfg = get_or_create_research_config(db)
    cfg.is_running = True
    cfg.updated_at_utc = now_utc()
    db.commit()
    return {"status": "STARTED", "is_running": True, "daily_trial_budget": cfg.daily_trial_budget}


@router.post("/stop")
def stop_ai_research_loop(db: Session = Depends(get_db)) -> Dict[str, Any]:
    cfg = get_or_create_research_config(db)
    cfg.is_running = False
    cfg.updated_at_utc = now_utc()
    db.commit()
    return {"status": "STOPPED", "is_running": False}


@router.post("/step")
async def run_ai_research_step(
    payload: Optional[ResearchStepSchema] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Trigger one synchronous autonomous research cycle immediately (generate -> filter/dedupe -> factory)."""
    req = payload or ResearchStepSchema()
    try:
        res = await ai_research_scheduler.run_single_cycle_async(
            db,
            override_raw_spec=req.override_spec,
            override_dsl_raw=req.override_dsl,
            cycle_mode=req.cycle_mode,
            force_execute=req.auto_execute,
        )
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/proposals")
def list_ai_research_proposals(
    status: Optional[str] = Query(None),
    review_status: Optional[str] = Query(None),
    symbol: Optional[str] = Query(None),
    limit: int = Query(60, ge=1, le=200),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """List AI Strategy Lab proposals, operator review queue, and AI notebook log."""
    auto_expire_stale_pending_proposals(db)
    q = db.query(AIStrategyProposal)
    if status:
        q = q.filter(AIStrategyProposal.status == status.upper())
    if review_status:
        q = q.filter(AIStrategyProposal.operator_review_status == review_status.upper())
    if symbol:
        q = q.filter(AIStrategyProposal.symbol == symbol.upper())
    rows = q.order_by(desc(AIStrategyProposal.id)).limit(limit).all()

    combo_ids = sorted({int(r.combination_id) for r in rows if r.combination_id})
    lc_map: Dict[int, str] = {}
    wf_map: Dict[int, FactoryBacktestResult] = {}
    is_map: Dict[int, FactoryBacktestResult] = {}

    if combo_ids:
        for lc in (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id.in_(combo_ids))
            .order_by(desc(CombinationLifecycle.id))
            .all()
        ):
            if lc.combination_id not in lc_map:
                lc_map[lc.combination_id] = lc.status.upper()
        for res in (
            db.query(FactoryBacktestResult)
            .filter(FactoryBacktestResult.combination_id.in_(combo_ids))
            .order_by(desc(FactoryBacktestResult.id))
            .all()
        ):
            if res.window_type == "WF_OOS" and res.combination_id not in wf_map:
                wf_map[res.combination_id] = res
            elif res.window_type == "IS" and res.combination_id not in is_map:
                is_map[res.combination_id] = res

    return {
        "items": [
            _serialize_proposal(p, combo_lc_map=lc_map, combo_wf_map=wf_map, combo_is_map=is_map)
            for p in rows
        ],
        "total": len(rows),
        "model_stats": compute_model_pass_rates(db),
    }


@router.post("/proposals/{proposal_id}/review")
def review_ai_proposal(
    proposal_id: int,
    payload: ProposalReviewSchema,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Operator review queue action: APPROVE (runs through factory if untested) or REJECT with reason (+ optional rule)."""
    prop = db.query(AIStrategyProposal).filter(AIStrategyProposal.id == proposal_id).first()
    if not prop:
        raise HTTPException(status_code=404, detail=f"AIStrategyProposal #{proposal_id} not found.")

    action = payload.action.strip().upper()
    if action not in ("APPROVE", "REJECT"):
        raise HTTPException(status_code=400, detail="action must be APPROVE or REJECT.")

    created_rule = None
    if payload.add_rule is not None:
        rt = payload.add_rule.rule_type.strip().upper()
        if rt not in ("DO", "DONT"):
            raise HTTPException(status_code=400, detail="add_rule.rule_type must be DO or DONT.")
        parsed_m = parse_operator_rule_matcher(
            rule_text=payload.add_rule.rule_text.strip(),
            rule_type=rt,
            scope_pair=(payload.add_rule.scope_pair or "ALL").strip().upper(),
            scope_setup=(payload.add_rule.scope_setup or "ALL").strip(),
            scope_session=(payload.add_rule.scope_session or "ALL").strip().upper(),
            explicit_matcher=payload.add_rule.matcher,
        )
        is_conf = bool(payload.add_rule.confirmed)
        rule_obj = OperatorRule(
            rule_text=payload.add_rule.rule_text.strip(),
            rule_type=rt,
            scope_pair=(payload.add_rule.scope_pair or "ALL").strip().upper(),
            scope_setup=(payload.add_rule.scope_setup or "ALL").strip(),
            scope_session=(payload.add_rule.scope_session or "ALL").strip().upper(),
            matcher_json=json.dumps(parsed_m),
            created_by=payload.reviewed_by or "operator",
            active=bool(is_conf and payload.add_rule.active),
            confirmed_by=(payload.reviewed_by or "operator") if is_conf else None,
            confirmed_at_utc=now_utc() if is_conf else None,
            created_at_utc=now_utc(),
            updated_at_utc=now_utc(),
        )
        db.add(rule_obj)
        db.flush()
        created_rule = _serialize_rule(rule_obj)

    prop.reviewed_by = payload.reviewed_by or "operator"
    prop.reviewed_at_utc = now_utc()
    prop.operator_review_reason = (payload.reason or "").strip() or None

    if action == "REJECT":
        prop.operator_review_status = "REJECTED"
        if prop.status in ("PROPOSED", "APPROVED"):
            prop.status = "REJECTED"
        prop.updated_at_utc = now_utc()
        db.commit()
        return {
            "status": "REJECTED",
            "proposal_id": prop.id,
            "reason": prop.operator_review_reason,
            "created_rule": created_rule,
        }

    # APPROVE — refuse approving REJECTED or INSUFFICIENT_DATA / INSUFFICIENT_HISTORY / AUTO_EXPIRED items
    prop_st_u = str(prop.status or "").upper()
    rev_st_u = str(prop.operator_review_status or "").upper()
    if prop_st_u in ("REJECTED", "INSUFFICIENT_HISTORY", "INSUFFICIENT_DATA", "BLOCKED_NO_DATA", "DQ_BLOCKED", "FAILED", "LLM_ERROR") or rev_st_u in ("REJECTED", "BLOCKED_NO_DATA", "AUTO_EXPIRED"):
        raise HTTPException(
            status_code=400,
            detail=f"APPROVE_BLOCKED: Cannot approve proposal #{prop.id} with status={prop.status} / review={prop.operator_review_status}.",
        )
    if prop.combination_id:
        latest_lc = (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id == prop.combination_id)
            .order_by(desc(CombinationLifecycle.id))
            .first()
        )
        if latest_lc and str(latest_lc.status or "").upper() in ("REJECTED", "INSUFFICIENT_DATA", "RETIRED"):
            raise HTTPException(
                status_code=400,
                detail=f"APPROVE_BLOCKED: Combination #{prop.combination_id} is {latest_lc.status} by Phase 4 Factory.",
            )
        is_row = (
            db.query(FactoryBacktestResult)
            .filter(
                FactoryBacktestResult.combination_id == prop.combination_id,
                FactoryBacktestResult.window_type == "IS",
            )
            .order_by(desc(FactoryBacktestResult.id))
            .first()
        )
        if is_row is not None and int(is_row.trades or 0) < MIN_EVIDENCE_TRADES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"APPROVE_BLOCKED: INSUFFICIENT_DATA — only {int(is_row.trades or 0)} IS trades "
                    f"(minimum {MIN_EVIDENCE_TRADES} required)."
                ),
            )

    prop.operator_review_status = "APPROVED"
    prop.updated_at_utc = now_utc()
    db.commit()

    exec_res = None
    if prop.status == "PROPOSED":
        cfg = get_or_create_research_config(db)
        if get_daily_trials_used(db) >= max(1, int(cfg.daily_trial_budget or 50)):
            raise HTTPException(
                status_code=429,
                detail="DAILY_TRIAL_BUDGET_REACHED: Increase daily trial budget or wait for next UTC day.",
            )
        exec_res = execute_proposal_in_factory(db, prop)

    return {
        "status": "APPROVED",
        "proposal_id": prop.id,
        "execution": exec_res,
        "created_rule": created_rule,
    }


@router.post("/proposals/expire-stale")
def expire_stale_pending_proposals_endpoint(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Manually trigger cleanup of stale PENDING review proposals (REJECTED/INSUFFICIENT_DATA/FAILED)."""
    expired_ids = auto_expire_stale_pending_proposals(db)
    return {"status": "SUCCESS", "expired_count": len(expired_ids), "expired_ids": expired_ids}


class OperatorRuleBulkActionSchema(BaseModel):
    action: str = Field(..., description="ACTIVATE_CONFIRMED | DELETE_INACTIVE")


@router.post("/rules/bulk-action")
def bulk_action_operator_rules(
    payload: OperatorRuleBulkActionSchema,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Activate all confirmed inactive LLM guidance rules or delete inactive ones cleanly."""
    act = payload.action.strip().upper()
    if act not in ("ACTIVATE_CONFIRMED", "DELETE_INACTIVE"):
        raise HTTPException(status_code=400, detail="action must be ACTIVATE_CONFIRMED or DELETE_INACTIVE.")

    now = now_utc()
    if act == "ACTIVATE_CONFIRMED":
        rows = (
            db.query(OperatorRule)
            .filter(OperatorRule.active == False, OperatorRule.confirmed_at_utc.isnot(None))  # noqa: E712
            .all()
        )
        for r in rows:
            r.active = True
            r.updated_at_utc = now
        db.commit()
        return {"status": "SUCCESS", "action": act, "affected_count": len(rows)}

    rows = db.query(OperatorRule).filter(OperatorRule.active == False).all()  # noqa: E712
    n = len(rows)
    for r in rows:
        db.delete(r)
    db.commit()
    return {"status": "SUCCESS", "action": act, "affected_count": n}


@router.get("/rules")
def list_operator_rules(
    active_only: bool = Query(False),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    q = db.query(OperatorRule)
    if active_only:
        q = q.filter(OperatorRule.active == True)  # noqa: E712
    rows = q.order_by(desc(OperatorRule.id)).all()
    return {"items": [_serialize_rule(r) for r in rows], "total": len(rows)}


@router.post("/rules/preview")
def preview_operator_rule(payload: OperatorRuleCreateSchema) -> Dict[str, Any]:
    """Parse an operator rule into deterministic `matcher_json` for UI inspection before confirming."""
    rt = payload.rule_type.strip().upper()
    if rt not in ("DO", "DONT"):
        raise HTTPException(status_code=400, detail="rule_type must be DO or DONT.")
    parsed = parse_operator_rule_matcher(
        rule_text=payload.rule_text.strip(),
        rule_type=rt,
        scope_pair=(payload.scope_pair or "ALL").strip().upper(),
        scope_setup=(payload.scope_setup or "ALL").strip(),
        scope_session=(payload.scope_session or "ALL").strip().upper(),
        explicit_matcher=payload.matcher,
    )
    return {"status": "PREVIEW", "parsed_matcher": parsed}


@router.post("/rules/test")
def test_operator_rule(payload: OperatorRuleTestSchema, db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Dry-run a draft or saved operator rule against past proposals and list every proposal it would block."""
    if payload.rule_id is not None:
        r = db.query(OperatorRule).filter(OperatorRule.id == payload.rule_id).first()
        if not r:
            raise HTTPException(status_code=404, detail=f"OperatorRule #{payload.rule_id} not found.")
        explicit_m = None
        if r.matcher_json:
            try:
                loaded = json.loads(r.matcher_json)
                if isinstance(loaded, dict):
                    explicit_m = {
                        k: v
                        for k, v in loaded.items()
                        if k not in ("rule_type", "scope_pair", "scope_setup", "scope_session", "extracted_constraints", "scope_block_all")
                    } or None
            except Exception:
                pass
        return test_operator_rule_against_proposals(
            db,
            rule_text=r.rule_text,
            rule_type=r.rule_type,
            scope_pair=r.scope_pair,
            scope_setup=r.scope_setup,
            scope_session=r.scope_session,
            explicit_matcher=explicit_m,
            limit=payload.limit,
        )

    if not payload.rule_text or not payload.rule_text.strip():
        raise HTTPException(status_code=400, detail="Provide either rule_id or rule_text to test a rule.")
    return test_operator_rule_against_proposals(
        db,
        rule_text=payload.rule_text.strip(),
        rule_type=payload.rule_type,
        scope_pair=payload.scope_pair,
        scope_setup=payload.scope_setup,
        scope_session=payload.scope_session,
        explicit_matcher=payload.matcher,
        limit=payload.limit,
    )


@router.post("/rules")
def create_operator_rule(payload: OperatorRuleCreateSchema, db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Create an operator rule with parsed `matcher_json`. Starts INACTIVE until explicitly confirmed."""
    rt = payload.rule_type.strip().upper()
    if rt not in ("DO", "DONT"):
        raise HTTPException(status_code=400, detail="rule_type must be DO or DONT.")
    sp = (payload.scope_pair or "ALL").strip().upper()
    ss = (payload.scope_setup or "ALL").strip()
    ses = (payload.scope_session or "ALL").strip().upper()
    parsed_m = parse_operator_rule_matcher(
        rule_text=payload.rule_text.strip(),
        rule_type=rt,
        scope_pair=sp,
        scope_setup=ss,
        scope_session=ses,
        explicit_matcher=payload.matcher,
    )
    is_conf = bool(payload.confirmed)
    eff_pair = str(parsed_m.get("scope_pair") or sp).strip().upper() or "ALL"
    eff_setup = str(parsed_m.get("scope_setup") or ss).strip() or "ALL"
    eff_session = str(parsed_m.get("scope_session") or ses).strip().upper() or "ALL"
    r = OperatorRule(
        rule_text=payload.rule_text.strip(),
        rule_type=rt,
        scope_pair=eff_pair,
        scope_setup=eff_setup,
        scope_session=eff_session,
        matcher_json=json.dumps(parsed_m),
        created_by=(payload.created_by or "operator").strip(),
        active=bool(is_conf and payload.active),
        confirmed_by=(payload.created_by or "operator").strip() if is_conf else None,
        confirmed_at_utc=now_utc() if is_conf else None,
        created_at_utc=now_utc(),
        updated_at_utc=now_utc(),
    )
    db.add(r)
    db.commit()
    db.refresh(r)
    return {
        "status": "ACTIVE" if r.active else "PENDING_CONFIRMATION",
        "rule": _serialize_rule(r),
        "parsed_matcher": parsed_m,
    }


@router.post("/rules/{rule_id}/confirm")
def confirm_operator_rule(
    rule_id: int,
    payload: Optional[OperatorRuleConfirmSchema] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Explicit operator confirmation activating a parsed operator rule."""
    r = db.query(OperatorRule).filter(OperatorRule.id == rule_id).first()
    if not r:
        raise HTTPException(status_code=404, detail=f"OperatorRule #{rule_id} not found.")
    req = payload or OperatorRuleConfirmSchema()
    if req.matcher is not None:
        r.matcher_json = json.dumps(req.matcher)
    elif not r.matcher_json:
        r.matcher_json = json.dumps(
            parse_operator_rule_matcher(
                rule_text=r.rule_text,
                rule_type=r.rule_type,
                scope_pair=r.scope_pair,
                scope_setup=r.scope_setup,
                scope_session=r.scope_session,
            )
        )
    r.confirmed_by = (req.confirmed_by or "operator").strip()
    r.confirmed_at_utc = now_utc()
    r.active = True
    r.updated_at_utc = now_utc()
    db.commit()
    db.refresh(r)
    return {"status": "CONFIRMED_ACTIVE", "rule": _serialize_rule(r)}


@router.get("/daily-digest")
def get_daily_research_digest(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Preview today's AI Strategy Lab daily research digest."""
    return generate_daily_research_digest(db)


@router.post("/daily-digest/send")
async def trigger_daily_research_digest(
    payload: Optional[DailyDigestSendSchema] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Send today's once-per-day AI Strategy Lab Telegram digest (idempotent unless force=True)."""
    req = payload or DailyDigestSendSchema()
    return await send_daily_research_digest(db, force=req.force)


@router.post("/weekly-backfill")
async def trigger_weekly_sunday_backfill(
    force: bool = Query(False, description="Force run even if not Sunday or already ran today"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Run Sunday weekly auto-backfill with DataQualityReport; blocks pairs whose DQ fails."""
    return await run_weekly_sunday_backfill(db, force=force)


@router.patch("/rules/{rule_id}")
def update_operator_rule(
    rule_id: int,
    payload: OperatorRuleUpdateSchema,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    r = db.query(OperatorRule).filter(OperatorRule.id == rule_id).first()
    if not r:
        raise HTTPException(status_code=404, detail=f"OperatorRule #{rule_id} not found.")
    if payload.rule_text is not None and payload.rule_text.strip():
        r.rule_text = payload.rule_text.strip()
    if payload.rule_type is not None:
        rt = payload.rule_type.strip().upper()
        if rt not in ("DO", "DONT"):
            raise HTTPException(status_code=400, detail="rule_type must be DO or DONT.")
        r.rule_type = rt
    if payload.scope_pair is not None:
        r.scope_pair = payload.scope_pair.strip().upper() or "ALL"
    if payload.scope_setup is not None:
        r.scope_setup = payload.scope_setup.strip() or "ALL"
    if payload.scope_session is not None:
        r.scope_session = payload.scope_session.strip().upper() or "ALL"
    if payload.matcher is not None:
        r.matcher_json = json.dumps(payload.matcher)
    if payload.active is not None:
        r.active = bool(payload.active)
    r.updated_at_utc = now_utc()
    db.commit()
    db.refresh(r)
    return {"status": "SUCCESS", "rule": _serialize_rule(r)}


@router.delete("/rules/{rule_id}")
def delete_operator_rule(rule_id: int, db: Session = Depends(get_db)) -> Dict[str, Any]:
    r = db.query(OperatorRule).filter(OperatorRule.id == rule_id).first()
    if not r:
        raise HTTPException(status_code=404, detail=f"OperatorRule #{rule_id} not found.")
    db.delete(r)
    db.commit()
    return {"status": "SUCCESS", "deleted_id": rule_id}


@router.get("/setups")
def list_ai_invented_setups(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """List AI-invented Building-Block DSL setup families with plain-English logic & per-pair performance."""
    setups = db.query(AIInventedSetup).order_by(desc(AIInventedSetup.id)).all()
    family_ids = [s.family_id for s in setups]

    combos_by_family: Dict[str, List[Combination]] = {fid: [] for fid in family_ids}
    combo_ids: List[int] = []
    if family_ids:
        for c in db.query(Combination).filter(Combination.strategy_id.in_(family_ids)).all():
            combos_by_family.setdefault(c.strategy_id, []).append(c)
            combo_ids.append(int(c.id))

    wf_map: Dict[int, FactoryBacktestResult] = {}
    is_map: Dict[int, FactoryBacktestResult] = {}
    lc_map: Dict[int, str] = {}
    if combo_ids:
        for res in (
            db.query(FactoryBacktestResult)
            .filter(FactoryBacktestResult.combination_id.in_(combo_ids))
            .order_by(desc(FactoryBacktestResult.id))
            .all()
        ):
            if res.window_type == "WF_OOS" and res.combination_id not in wf_map:
                wf_map[res.combination_id] = res
            elif res.window_type == "IS" and res.combination_id not in is_map:
                is_map[res.combination_id] = res
        for lc in (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id.in_(combo_ids))
            .order_by(desc(CombinationLifecycle.id))
            .all()
        ):
            if lc.combination_id not in lc_map:
                lc_map[lc.combination_id] = str(lc.status or "").upper()

    items: List[Dict[str, Any]] = []
    for s in setups:
        per_pair: Dict[str, Dict[str, Any]] = {}
        for c in combos_by_family.get(s.family_id, []):
            sym = str(c.symbol).upper()
            wf = wf_map.get(c.id)
            isr = is_map.get(c.id)
            lc_st = lc_map.get(c.id, "CANDIDATE")
            # Trades, PF and expectancy must all come from the SAME window (preferring non-empty WF_OOS,
            # else non-empty IS, else whichever row exists).
            is_trades = int(isr.trades or 0) if isr is not None else 0
            oos_trades = int(wf.trades or 0) if wf is not None else 0
            src = wf if (wf is not None and oos_trades > 0) else (isr if (isr is not None and is_trades > 0) else (wf or isr))
            trades_val = int(src.trades or 0) if src is not None else 0
            insuff = max(is_trades, oos_trades) < MIN_EVIDENCE_TRADES
            exp_r = float(src.expectancy_r or 0.0) if src is not None else 0.0
            pf_val = cap_profit_factor(src.profit_factor if src is not None else 0.0)
            metrics_window = "WF_OOS" if (src is wf and wf is not None) else ("IS" if (src is isr and isr is not None) else None)
            cur = per_pair.get(sym)
            if cur is None or (not insuff and (cur["insufficient_evidence"] or exp_r > cur["expectancy_r"])):
                per_pair[sym] = {
                    "symbol": sym,
                    "combination_id": c.id,
                    "trades": trades_val,
                    "is_trades": is_trades,
                    "oos_trades": oos_trades,
                    "metrics_window": metrics_window,
                    "profit_factor": pf_val,
                    "expectancy_r": round(exp_r, 4),
                    "lifecycle_stage": lc_st,
                    "insufficient_evidence": insuff,
                    "can_send_to_shadow": (
                        (not insuff)
                        and lc_st in ("BACKTEST_PASSED", "VALIDATED")
                        and str(s.status or "").upper() != "BANNED"
                    ),
                    "trials": 1 if cur is None else cur["trials"] + 1,
                }
            else:
                cur["trials"] += 1

        try:
            dsl_obj = json.loads(s.dsl_json or "{}")
        except Exception:
            dsl_obj = {}
        # Normalize stored (possibly legacy) DSL through the same validator: only used params
        # are shown, and plain-English logic is re-rendered with a single session line.
        plain_english = s.plain_english_logic
        dsl_warnings: List[str] = []
        norm = normalize_dsl_setup(dsl_obj, legacy=True)
        if norm.ok and norm.spec is not None:
            dsl_obj = norm.normalized
            plain_english = describe_dsl_plain_english(norm.spec)
            dsl_warnings = list(norm.warnings)
        elif dsl_obj:
            dsl_warnings = [f"DSL_LOAD_ERROR: {norm.error}"]

        items.append(
            {
                "id": s.id,
                "family_id": s.family_id,
                "logic_hash": s.logic_hash,
                "name": s.name,
                "symbol_scope": s.symbol_scope,
                "asset_class": s.asset_class,
                "plain_english_logic": plain_english,
                "rationale": s.rationale,
                "dsl": dsl_obj,
                "dsl_warnings": dsl_warnings,
                "llm_model": s.llm_model,
                "source": s.source,
                "status": s.status,
                "operator_rule_id": s.operator_rule_id,
                "ban_reason": s.ban_reason,
                "per_pair_stats": list(per_pair.values()),
                "created_at_utc": s.created_at_utc.isoformat() if s.created_at_utc else None,
                "created_at_ist": to_ist_str(s.created_at_utc) if s.created_at_utc else None,
            }
        )
    return {"items": items, "total": len(items)}


@router.post("/setups/{setup_id}/decision")
def decide_ai_invented_setup(
    setup_id: int,
    payload: InventedSetupDecisionSchema,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Operator Keep/Ban decision on an AI-invented setup family. Banning auto-creates an active DONT rule."""
    s = db.query(AIInventedSetup).filter(AIInventedSetup.id == setup_id).first()
    if not s:
        raise HTTPException(status_code=404, detail=f"AIInventedSetup #{setup_id} not found.")

    action = payload.action.strip().upper()
    if action not in ("KEEP", "BAN"):
        raise HTTPException(status_code=400, detail="action must be KEEP or BAN.")

    now = now_utc()
    created_rule = None

    if action == "KEEP":
        s.status = "KEPT"
        s.ban_reason = None
        if s.operator_rule_id:
            old_rule = db.query(OperatorRule).filter(OperatorRule.id == s.operator_rule_id).first()
            if old_rule:
                old_rule.active = False
        s.updated_at_utc = now
        db.commit()
        return {"status": "KEPT", "setup_id": s.id, "family_id": s.family_id}

    # BAN -> mark BANNED + create active confirmed DONT OperatorRule so future cycles never re-test it!
    reason = (payload.reason or f"Operator banned AI-invented setup family '{s.name}' ({s.family_id})").strip()
    s.status = "BANNED"
    s.ban_reason = reason
    matcher = {
        "rule_type": "DONT",
        "scope_pair": "ALL",
        "scope_setup": s.family_id,
        "scope_session": "ALL",
        "scope_block_all": True,
        "banned_logic_hash": s.logic_hash,
    }
    rule_obj = OperatorRule(
        rule_text=f"DONT use banned AI setup '{s.name}' ({s.family_id}): {reason}",
        rule_type="DONT",
        scope_pair="ALL",
        scope_setup=s.family_id,
        scope_session="ALL",
        matcher_json=json.dumps(matcher),
        created_by=payload.decided_by or "operator",
        active=True,
        confirmed_by=payload.decided_by or "operator",
        confirmed_at_utc=now,
        created_at_utc=now,
        updated_at_utc=now,
    )
    db.add(rule_obj)
    db.flush()
    s.operator_rule_id = rule_obj.id
    s.updated_at_utc = now
    db.commit()
    db.refresh(rule_obj)
    created_rule = _serialize_rule(rule_obj)
    return {
        "status": "BANNED",
        "setup_id": s.id,
        "family_id": s.family_id,
        "operator_rule": created_rule,
    }


@router.get("/wallet")
def get_strategy_wallet(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """List Strategy Wallet entries (DEMO auto-enabled at min lot; LIVE strictly manual)."""
    from backend.app.strategy_factory.strategy_wallet import (
        evaluate_wallet_demo_retirement,
        list_wallet_entries,
    )

    eval_summary = evaluate_wallet_demo_retirement(db)
    items = list_wallet_entries(db, limit=limit)
    return {
        "count": len(items),
        "items": items,
        "demo_retirement_check": eval_summary,
    }


@router.post("/wallet/{wallet_id}/toggle")
def toggle_wallet_demo(wallet_id: int, db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Toggle DEMO execution on/off for a Strategy Wallet entry (never touches LIVE)."""
    from backend.app.strategy_factory.promotion_manager import get_combination_status
    from backend.app.strategy_factory.strategy_wallet import serialize_wallet_row, start_wallet_strategy_on_demo

    row = db.query(StrategyWallet).filter(StrategyWallet.id == wallet_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Wallet entry #{wallet_id} not found.")
    if row.status == "RETIRED":
        raise HTTPException(status_code=400, detail="Retired wallet strategy cannot be re-enabled.")
    row.demo_enabled = not bool(row.demo_enabled)
    on_trial = bool(row.combination_id) and get_combination_status(db, int(row.combination_id)) == "PROBATION"
    row.status = ("PROBATION" if on_trial else "DEMO_ACTIVE") if row.demo_enabled else "DEMO_PAUSED"
    row.live_enabled = False
    row.updated_at_utc = now_utc()
    db.commit()
    if row.demo_enabled:
        start_wallet_strategy_on_demo(db, row, actor="operator")
    db.refresh(row)
    return {"status": "UPDATED", "item": serialize_wallet_row(row)}


@router.post("/wallet/{wallet_id}/retire")
def retire_wallet_entry(
    wallet_id: int,
    reason: str = Query("Manually retired by operator"),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Retire a Strategy Wallet entry from DEMO execution."""
    from backend.app.strategy_factory.strategy_wallet import record_wallet_retirement, serialize_wallet_row

    row = db.query(StrategyWallet).filter(StrategyWallet.id == wallet_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Wallet entry #{wallet_id} not found.")
    row.status = "RETIRED"
    row.demo_enabled = False
    row.live_enabled = False
    row.retire_reason = reason[:300]
    record_wallet_retirement(db, row, actor="operator")
    row.updated_at_utc = now_utc()
    db.commit()
    db.refresh(row)
    return {"status": "RETIRED", "item": serialize_wallet_row(row)}


@router.post("/wallet/evaluate")
def evaluate_wallet_entries(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Run 20-trade DEMO expectancy auto-retirement pass across Strategy Wallet."""
    from backend.app.strategy_factory.strategy_wallet import evaluate_wallet_demo_retirement

    return evaluate_wallet_demo_retirement(db)

