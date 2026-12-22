"""Trades, Live Summary & Execution Routes."""

from decimal import Decimal
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from backend.app.core.account_state import account_state_service
from backend.app.core.clock_sync import to_ist_str, now_utc
from backend.app.core.instruments import resolve_mt5_symbol, get_symbol_spec, format_symbol_price
from backend.app.core.risk_engine import risk_engine
from backend.app.core.risk_governor import risk_governor
from backend.app.db.models import TradeLedger, AppSettings, MT5AccountProfile, StrategyWallet
from backend.app.db.epoch_utils import compute_epoch_kpis, epoch_trade_filter, get_pnl_reset_timestamp
from backend.app.db.session import get_db
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.mt5_bridge.mt5_actor import mt5_actor, PriorityLevel
from backend.app.mt5_bridge.order_executor import order_executor

router = APIRouter(prefix="/trades", tags=["Trades & Execution"])


class ExecuteOrderSchema(BaseModel):
    symbol: str = Field(..., description="Target instrument e.g. GOLD#, EURUSD#, BTCUSD#")
    order_type: str = Field(..., description="'BUY' or 'SELL'")
    lots: float = Field(0.01, ge=0.01, le=100.0, description="Volume in lots")
    sl: float = Field(..., description="Mandatory hard stop-loss price (Zero-Naked Invariant)")
    tp: Optional[float] = Field(None, description="Optional take-profit price")
    comment: Optional[str] = Field("Manual Portal Execution", description="Order comment")


@router.post("/execute")
async def execute_manual_order(payload: ExecuteOrderSchema, db: Session = Depends(get_db)):
    """Execute manual BUY or SELL order via unified OrderExecutor with mandatory hard broker SL."""
    if payload.sl <= 0:
        raise HTTPException(status_code=400, detail="MANDATORY_SL_REQUIRED: Stop-loss must be strictly greater than 0.")
    if not mt5_connector.is_connected:
        raise HTTPException(status_code=503, detail="MT5 terminal is disconnected. Cannot execute trade.")

    spec = get_symbol_spec(payload.symbol)
    resolved_canon = spec.symbol if spec else payload.symbol
    st_cur = db.query(AppSettings).filter_by(id=1).first()
    active_type = st_cur.active_account_type if st_cur else "DEMO"

    # Single-authority RiskGovernor check before manual order_send
    rg_dec = risk_governor.evaluate_pre_trade(
        db,
        symbol=resolved_canon,
        direction=payload.order_type.upper(),
        mode="MANUAL",
        account_type=active_type,
        commit_state=True,
    )
    if not rg_dec.allowed:
        raise HTTPException(
            status_code=400,
            detail={"error": rg_dec.code, "action": rg_dec.action, "message": rg_dec.reason},
        )

    exec_res = await order_executor.execute_manual_order(
        symbol=payload.symbol,
        order_type=payload.order_type,
        lots=float(payload.lots),
        sl=float(payload.sl),
        tp=float(payload.tp) if payload.tp is not None else None,
        comment=payload.comment or "Manual Portal Execution",
        db=db,
        account_type=active_type,
    )
    if not exec_res.ok:
        raise HTTPException(status_code=400, detail={"error": "ORDER_REJECTED", "message": exec_res.message})

    executed_sym = exec_res.symbol or resolved_canon
    executed_lots = exec_res.lots or float(payload.lots)
    executed_price = exec_res.fill_price
    executed_ticket = exec_res.ticket
    executed_sl = exec_res.final_sl or float(payload.sl)
    executed_tp = exec_res.final_tp
    msg = exec_res.message

    # Enrich the write-ahead TradeLedger row (or create if write-ahead was skipped)
    try:
        sl_dist = abs(executed_price - executed_sl) if executed_price > 0 else 0.0
        default_tp1 = (
            executed_price + (1.5 * sl_dist)
            if payload.order_type.upper() == "BUY"
            else executed_price - (1.5 * sl_dist)
        )
        tp1_val = Decimal(str(round(executed_tp if executed_tp > 0 else default_tp1, spec.digits if spec else 2)))
        trade_rec = (
            db.query(TradeLedger).filter_by(id=exec_res.ledger_id).first()
            if getattr(exec_res, "ledger_id", None) is not None
            else None
        )
        if trade_rec is not None:
            trade_rec.symbol = executed_sym
            trade_rec.tp1 = tp1_val
            trade_rec.tp2 = tp1_val
            trade_rec.ai_analysis_summary = payload.comment or "Manual Portal Execution"
        else:
            trade_rec = TradeLedger(
                account_type=active_type,
                position_id=executed_ticket,
                order_ticket=executed_ticket,
                symbol=executed_sym,
                magic_number=999999,
                mode="MANUAL",
                direction=payload.order_type.upper(),
                status="OPEN",
                lots=Decimal(str(executed_lots)),
                initial_lots=Decimal(str(executed_lots)),
                entry_price=Decimal(str(executed_price)),
                sl=Decimal(str(executed_sl)),
                initial_sl=Decimal(str(executed_sl)),
                tp1=tp1_val,
                tp2=tp1_val,
                entry_order_type="MARKET",
                ai_analysis_summary=payload.comment or "Manual Portal Execution",
                opened_at_utc=now_utc(),
            )
            db.add(trade_rec)
        db.commit()
    except Exception:
        db.rollback()

    return {
        "status": "SUCCESS",
        "symbol": executed_sym,
        "order_type": payload.order_type.upper(),
        "lots": executed_lots,
        "executed_price": executed_price,
        "ticket": executed_ticket,
        "message": msg,
        "timestamp_ist": to_ist_str(now_utc()),
    }


@router.get("/live-summary")
async def get_live_summary(db: Session = Depends(get_db)):
    """Fetch live trading state, margin usage %, floating PnL, and today's closed PnL."""
    st = db.query(AppSettings).filter_by(id=1).first()
    active_type = st.active_account_type if st else "DEMO"

    open_positions = []
    acc_snap = account_state_service.get_account_state(db=db, account_type=active_type)
    balance = acc_snap.balance
    equity = acc_snap.equity
    margin_used = acc_snap.margin
    floating_pnl = acc_snap.floating_pnl

    if mt5_connector.is_connected:
        open_positions = await mt5_connector.get_open_positions()
        if acc_snap.source != "MT5_LIVE":
            floating_pnl = sum(p.get("profit", 0.0) for p in open_positions)
            margin_used = sum(p.get("margin", 0.0) for p in open_positions) if open_positions else 0.0

    # Closed trades scoped to current P&L epoch
    kpis = compute_epoch_kpis(db, account_type=active_type, scope="current")
    today_net_pnl = kpis["net_pnl"]
    today_gross_pnl = kpis["gross_pnl"]
    today_fees = kpis["fees_drag"]
    reset_ts = get_pnl_reset_timestamp(db)

    margin_usage_pct = (margin_used / equity * 100.0) if equity > 0 else 0.0

    return {
        "active_account_type": active_type,
        "is_connected": mt5_connector.is_connected,
        "balance": balance,
        "equity": equity,
        "floating_pnl": round(floating_pnl, 2),
        "margin_used": round(margin_used, 2),
        "margin_usage_pct": round(margin_usage_pct, 2),
        "margin_ceiling_pct": float(st.max_margin_usage_pct) if st else 15.0,
        "daily_dd_limit_pct": float(st.daily_dd_limit_pct) if st else 2.0,
        "weekly_dd_limit_pct": float(st.weekly_dd_limit_pct) if st else 4.0,
        "monthly_dd_limit_pct": float(getattr(st, "monthly_dd_limit_pct", 8.0) or 8.0) if st else 8.0,
        "today_closed_net_pnl": round(today_net_pnl, 2),
        "today_closed_gross_pnl": round(today_gross_pnl, 2),
        "today_fees_drag": round(today_fees, 2),
        "epoch_total_trades": kpis["total_trades"],
        "epoch_win_rate_pct": kpis["win_rate_pct"],
        "epoch_profit_factor": kpis["profit_factor"],
        "pnl_reset_timestamp_utc": reset_ts.isoformat() if reset_ts else None,
        "open_positions_count": len(open_positions),
        "open_positions": open_positions,
        "timestamp_utc": now_utc().isoformat(),
        "timestamp_ist": to_ist_str(now_utc()),
    }


def _parse_json_safe(raw: Optional[str]) -> Any:
    if not raw:
        return None
    try:
        import json
        return json.loads(raw)
    except Exception:
        return None


def trade_opened_by(t: TradeLedger, lab_names: Optional[Dict[int, str]] = None) -> Dict[str, str]:
    """Who opened a trade, in plain words: an AI Lab strategy, the main AI scan, a saved strategy, or a person."""
    source = str(getattr(t, "signal_source", None) or "").upper()
    combo_id = getattr(t, "combination_id", None)
    if combo_id is not None or source.startswith("FACTORY_"):
        name = (lab_names or {}).get(int(combo_id or 0)) or (f"strategy #{combo_id}" if combo_id else "strategy")
        return {"kind": "AI_LAB", "label": f"AI Lab: {name}"}
    if source in ("M1_TRIGGER_PLAN", "GEMINI_PLAN"):
        return {"kind": "AI_SCAN", "label": "AI market scan"}
    if source == "SANDBOX_STRATEGY":
        return {"kind": "SAVED_STRATEGY", "label": "Saved strategy"}
    if str(t.mode or "").upper() == "MANUAL" or "MANUAL" in source:
        return {"kind": "MANUAL", "label": "Manual"}
    return {"kind": "UNKNOWN", "label": "Not recorded"}


def _serialize_trade(t: TradeLedger, lab_names: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    strat_ids = _parse_json_safe(getattr(t, "strategy_ids_json", None))
    if not isinstance(strat_ids, list):
        strat_ids = [t.strategy_id] if getattr(t, "strategy_id", None) is not None else []
    return {
        "id": t.id,
        "account_type": t.account_type,
        "position_id": t.position_id,
        "symbol": t.symbol,
        "magic_number": t.magic_number,
        "mode": t.mode,
        "direction": t.direction,
        "status": t.status,
        "lots": float(t.lots),
        "entry_price": float(t.entry_price),
        "exit_price": float(t.exit_price) if t.exit_price else None,
        "sl": float(t.sl),
        "tp1": float(t.tp1),
        "tp2": float(t.tp2),
        "gross_pnl": float(t.gross_pnl),
        "commission": float(t.commission),
        "swap": float(t.swap),
        "net_pnl": float(t.net_pnl),
        "r_multiple": float(t.r_multiple) if t.r_multiple else None,
        "exit_reason": t.exit_reason,
        "loss_postmortem_text": t.loss_postmortem_text,
        "ai_analysis_summary": t.ai_analysis_summary,
        "strategy_id": getattr(t, "strategy_id", None),
        "strategy_ids": strat_ids,
        "signal_source": getattr(t, "signal_source", None),
        "combination_id": getattr(t, "combination_id", None),
        "opened_by": trade_opened_by(t, lab_names),
        "idempotency_key": getattr(t, "idempotency_key", None),
        "arbiter_decision": _parse_json_safe(getattr(t, "arbiter_decision_json", None)),
        "gate_result": _parse_json_safe(getattr(t, "gate_result_json", None)),
        "opened_at_utc": t.opened_at_utc.isoformat() if t.opened_at_utc else None,
        "closed_at_utc": t.closed_at_utc.isoformat() if t.closed_at_utc else None,
        "opened_at_ist": to_ist_str(t.opened_at_utc),
        "closed_at_ist": to_ist_str(t.closed_at_utc) if t.closed_at_utc else "-",
        "has_audit_trail": bool(getattr(t, "audit_trail_json", None)),
    }


@router.get("/{trade_id}/audit-trail")
def get_trade_audit_trail(trade_id: int, db: Session = Depends(get_db)):
    """Phase 6.3 Per-Trade Audit Trail: plan, gates passed, rule checks, Gemini output, order req/resp."""
    import json

    trade = db.query(TradeLedger).filter_by(id=trade_id).first()
    if not trade:
        raise HTTPException(status_code=404, detail=f"Trade #{trade_id} not found.")
    trail = {}
    if getattr(trade, "audit_trail_json", None):
        try:
            trail = json.loads(trade.audit_trail_json)
        except Exception:
            trail = {"raw": trade.audit_trail_json}
    return {
        "trade_id": trade.id,
        "symbol": trade.symbol,
        "account_type": trade.account_type,
        "mode": trade.mode,
        "direction": trade.direction,
        "status": trade.status,
        "position_id": trade.position_id,
        "signal_source": getattr(trade, "signal_source", None),
        "strategy_ids": _parse_json_safe(getattr(trade, "strategy_ids_json", None)) or [],
        "arbiter_decision": _parse_json_safe(getattr(trade, "arbiter_decision_json", None)),
        "gate_result": _parse_json_safe(getattr(trade, "gate_result_json", None)),
        "opened_at_ist": to_ist_str(trade.opened_at_utc),
        "audit_trail": trail,
    }


@router.get("")
@router.get("/history")
def get_trade_history(
    account_type: Optional[str] = None,
    symbol: Optional[str] = None,
    strategy_id: Optional[int] = Query(None, description="Filter trades attributed to a strategy ID"),
    scope: str = Query("current", description="current (active epoch) or all_time"),
    limit: int = Query(100, le=500),
    db: Session = Depends(get_db),
):
    """Fetch closed and active trades from TradeLedger (epoch-scoped by default, or scope=all_time)."""
    query = db.query(TradeLedger)
    if account_type:
        query = query.filter(TradeLedger.account_type == account_type.upper())
    if symbol:
        clean = symbol.rstrip("#")
        query = query.filter(
            (TradeLedger.symbol == symbol)
            | (TradeLedger.symbol == clean)
            | (TradeLedger.symbol == f"{clean}#")
        )
    if scope.lower() != "all_time":
        reset_ts = get_pnl_reset_timestamp(db)
        if reset_ts is not None:
            query = query.filter(epoch_trade_filter(reset_ts))
    trades = query.order_by(TradeLedger.opened_at_utc.desc()).limit(limit * 3 if strategy_id is not None else limit).all()
    if strategy_id is not None:
        filtered = []
        for t in trades:
            s_ids = _parse_json_safe(getattr(t, "strategy_ids_json", None)) or []
            if t.strategy_id == strategy_id or strategy_id in s_ids:
                filtered.append(t)
            if len(filtered) >= limit:
                break
        trades = filtered
    combo_ids = {int(t.combination_id) for t in trades if t.combination_id is not None}
    lab_names = (
        {
            int(w.combination_id): w.name
            for w in db.query(StrategyWallet).filter(StrategyWallet.combination_id.in_(combo_ids)).all()
        }
        if combo_ids
        else {}
    )
    return [_serialize_trade(t, lab_names) for t in trades]


@router.post("/panic-close")
@router.post("/panic-flatten")
async def execute_panic_close():
    """Emergency flatten all active open positions across the MT5 terminal."""
    # [FIX] HALT automation FIRST. Previously the scheduler kept running in AUTO after a panic flatten and
    # could re-enter on the next scan (PANIC_CLOSE exits are not in the post-exit cooldown list).
    halted = False
    try:
        from backend.app.db.session import SessionLocal

        with SessionLocal() as hdb:
            st = hdb.query(AppSettings).filter_by(id=1).first()
            if st and st.execution_mode != "HALTED":
                st.execution_mode = "HALTED"
                hdb.commit()
            halted = True
    except Exception:
        halted = False
    closed_cnt, errors = await mt5_connector.emergency_flatten_all()
    return {
        "execution_mode": "HALTED" if halted else None,
        "status": "EXECUTED",
        "positions_closed": closed_cnt,
        "errors": errors,
        "timestamp_ist": to_ist_str(now_utc()),
    }


@router.post("/{ticket}/close")
async def close_trade_by_ticket(ticket: int):
    """1-click close for a specific open MT5 position."""
    ok, msg = await mt5_connector.close_single_position(ticket)
    if not ok:
        raise HTTPException(status_code=400, detail={"error": "CLOSE_FAILED", "message": msg})
    return {"status": "SUCCESS", "message": msg, "ticket": ticket}
