"""Strategy Lab & $100 Strategy Tester API Routes."""

from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
import pandas as pd
from sqlalchemy.orm import Session
from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.core.symbol_utils import resolve_broker_symbol
from backend.app.db.models import StrategyScript, BacktestRun, TradingPairBot
from backend.app.db.session import get_db
from backend.app.strategy_lab.sandbox import validate_strategy_ast
from backend.app.strategy_lab.backtester import backtester, fetch_mt5_ohlcv, VALID_COMBINE_MODES
from backend.app.strategy_lab.ohlcv_cache import list_cached_ohlcv, save_ohlcv_cache, validate_ohlcv_dataframe
from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES, cap_profit_factor
import io

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/strategies", tags=["Strategy Lab & Tester"])


# Pydantic Schemas
class StrategyValidateSchema(BaseModel):
    python_code: str = Field(..., description="Pasted Python strategy code")


class StrategyCreateSchema(BaseModel):
    name: str = Field(..., description="Strategy name")
    description: Optional[str] = None
    target_mode: str = Field("BOTH", description="SCALP, SWING, or BOTH")
    python_code: str = Field(..., description="Valid Python strategy code")
    default_params: Optional[Dict[str, Any]] = None


class StrategyUpdateSchema(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    target_mode: Optional[str] = None
    python_code: Optional[str] = None
    default_params: Optional[Dict[str, Any]] = None


class BacktestRequestSchema(BaseModel):
    strategy_id: Optional[int] = None
    strategy_code: Optional[str] = None
    symbol: str = "GOLD#"
    timeframe: str = "H1"
    test_mode: str = "ACCOUNT_100"  # ACCOUNT_100, PER_TRADE_100, PIPELINE_REPLAY
    combine_mode: str = "STRATEGY_ONLY"  # STRATEGY_ONLY, AI_RULES_ONLY, STRATEGY_AS_TRIGGER, STRATEGY_AS_FILTER
    trade_mode: str = "SCALP"  # SCALP or SWING
    bars_count: int = 500
    risk_pct: float = 1.0
    strategy_params: Optional[Dict[str, Any]] = None
    slippage_points: Optional[int] = None
    commission_per_lot: float = 0.0
    bars_data: Optional[List[Dict[str, Any]]] = None  # Uploaded or cached bar data
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    walk_forward: bool = False
    use_gemini_replay: bool = False
    gemini_max_calls: int = 20
    gate_config: Optional[Dict[str, Any]] = None
    strict_data_validation: bool = False


class ParameterSweepRequestSchema(BaseModel):
    strategy_id: Optional[int] = None
    strategy_code: Optional[str] = None
    symbol: str = "GOLD#"
    timeframe: str = "H1"
    test_mode: str = "ACCOUNT_100"
    combine_mode: str = "STRATEGY_ONLY"
    bars_count: int = 500
    param_grid: Dict[str, List[Any]] = Field(..., description="Parameter grid dict of param_name -> list of values")
    max_combinations: int = 36
    bars_data: Optional[List[Dict[str, Any]]] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None


class CompareModesRequestSchema(BaseModel):
    strategy_id: Optional[int] = None
    strategy_code: Optional[str] = None
    symbol: str = "GOLD#"
    timeframe: str = "M15"
    test_mode: str = "PIPELINE_REPLAY"
    bars_count: int = 500
    modes: Optional[List[str]] = None
    bars_data: Optional[List[Dict[str, Any]]] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None


class UploadOhlcvSchema(BaseModel):
    symbol: str = "GOLD#"
    timeframe: str = "M15"
    csv_text: Optional[str] = None
    bars_data: Optional[List[Dict[str, Any]]] = None


class AssignStrategySchema(BaseModel):
    scalp_strategy_id: Optional[int] = None
    swing_strategy_id: Optional[int] = None
    mode: Optional[str] = None
    planning_tf: Optional[str] = None
    execution_tf: Optional[str] = None


@router.get("")
def list_strategies(db: Session = Depends(get_db)):
    """List all available strategies (built-in and custom, excluding deleted)."""
    strategies = (
        db.query(StrategyScript)
        .filter((StrategyScript.is_deleted == False) | (StrategyScript.is_deleted.is_(None)))
        .order_by(StrategyScript.is_builtin.desc(), StrategyScript.id.asc())
        .all()
    )
    res = []
    for s in strategies:
        params = json.loads(s.default_params_json) if s.default_params_json else {}
        res.append({
            "id": s.id,
            "name": s.name,
            "description": s.description,
            "target_mode": s.target_mode,
            "python_code": s.python_code,
            "default_params": params,
            "is_builtin": s.is_builtin,
            "created_at_ist": to_ist_str(s.created_at_utc),
        })
    return res


@router.post("/validate")
def validate_code(payload: StrategyValidateSchema):
    """Dry-run AST security and syntax validation on pasted strategy code."""
    is_valid, msg, meta = validate_strategy_ast(payload.python_code)
    if not is_valid:
        return {"valid": False, "error": msg}
    return {
        "valid": True,
        "message": msg,
        "metadata": meta,
    }


@router.post("")
def create_strategy(payload: StrategyCreateSchema, db: Session = Depends(get_db)):
    """Save a new custom strategy script in MySQL."""
    is_valid, msg, _ = validate_strategy_ast(payload.python_code)
    if not is_valid:
        raise HTTPException(status_code=400, detail={"error": "AST_VALIDATION_FAILED", "message": msg})

    params_json = json.dumps(payload.default_params) if payload.default_params else None
    script = StrategyScript(
        name=payload.name,
        description=payload.description,
        target_mode=payload.target_mode.upper(),
        python_code=payload.python_code,
        default_params_json=params_json,
        is_builtin=False,
        created_at_utc=now_utc(),
    )
    db.add(script)
    db.commit()
    db.refresh(script)

    return {
        "status": "SUCCESS",
        "id": script.id,
        "name": script.name,
        "message": "Strategy saved successfully",
    }


@router.get("/{strategy_id}/trades")
def list_strategy_trades(
    strategy_id: int,
    account_type: Optional[str] = None,
    limit: int = Query(100, le=500),
    db: Session = Depends(get_db),
):
    """Phase 2.5 Per-Strategy Attributed Trade List (matches primary strategy_id or strategy_ids_json)."""
    from backend.app.db.models import TradeLedger
    from backend.app.api.routes.trades import _serialize_trade, _parse_json_safe

    script = db.query(StrategyScript).filter_by(id=strategy_id).first()
    if not script:
        raise HTTPException(status_code=404, detail=f"Strategy #{strategy_id} not found.")

    query = db.query(TradeLedger)
    if account_type:
        query = query.filter(TradeLedger.account_type == account_type.upper())

    candidates = query.order_by(TradeLedger.opened_at_utc.desc()).limit(max(limit * 4, 400)).all()
    matched = []
    for t in candidates:
        s_ids = _parse_json_safe(getattr(t, "strategy_ids_json", None)) or []
        if t.strategy_id == strategy_id or strategy_id in s_ids:
            matched.append(_serialize_trade(t))
        if len(matched) >= limit:
            break

    return {
        "strategy_id": strategy_id,
        "strategy_name": script.name,
        "count": len(matched),
        "trades": matched,
    }


@router.put("/{strategy_id}")
def update_strategy(strategy_id: int, payload: StrategyUpdateSchema, db: Session = Depends(get_db)):
    """Update a custom strategy (built-in strategies are protected)."""
    script = db.query(StrategyScript).filter_by(id=strategy_id).first()
    if not script:
        raise HTTPException(status_code=404, detail="Strategy not found")
    if script.is_builtin:
        raise HTTPException(status_code=403, detail="Built-in starter strategies cannot be modified.")

    if payload.python_code is not None:
        is_valid, msg, _ = validate_strategy_ast(payload.python_code)
        if not is_valid:
            raise HTTPException(status_code=400, detail={"error": "AST_VALIDATION_FAILED", "message": msg})
        script.python_code = payload.python_code

    if payload.name is not None:
        script.name = payload.name
    if payload.description is not None:
        script.description = payload.description
    if payload.target_mode is not None:
        script.target_mode = payload.target_mode.upper()
    if payload.default_params is not None:
        script.default_params_json = json.dumps(payload.default_params)

    db.commit()
    return {"status": "SUCCESS", "id": script.id, "message": "Strategy updated"}


@router.delete("/{strategy_id}")
def delete_strategy(strategy_id: int, db: Session = Depends(get_db)):
    """
    Delete any strategy (custom or built-in).
    Unassigns from TradingPairBot, unlinks BacktestRun, and marks is_deleted=True
    so startup boot will not revive it.
    """
    script = db.query(StrategyScript).filter_by(id=strategy_id).first()
    if not script:
        raise HTTPException(status_code=404, detail="Strategy not found")

    # 1. Unassign from any TradingPairBot
    db.query(TradingPairBot).filter(TradingPairBot.scalp_strategy_id == strategy_id).update(
        {TradingPairBot.scalp_strategy_id: None}
    )
    db.query(TradingPairBot).filter(TradingPairBot.swing_strategy_id == strategy_id).update(
        {TradingPairBot.swing_strategy_id: None}
    )

    # 2. Unlink from BacktestRun foreign keys to maintain referential integrity
    db.query(BacktestRun).filter(BacktestRun.strategy_id == strategy_id).update(
        {BacktestRun.strategy_id: None}
    )

    # 3. Soft-delete flag so built-ins or custom strategies are hidden and not auto-recreated
    script.is_deleted = True
    db.commit()
    return {"status": "SUCCESS", "message": f"Strategy #{strategy_id} ('{script.name}') deleted successfully."}


@router.post("/restore-defaults")
def restore_default_strategies(db: Session = Depends(get_db)):
    """Restore starter templates on demand."""
    from backend.app.strategy_lab.builtin_strategies import BUILTIN_STRATEGIES

    restored_count = 0
    for strat in BUILTIN_STRATEGIES:
        existing = db.query(StrategyScript).filter_by(name=strat["name"]).first()
        if existing:
            existing.is_deleted = False
            existing.python_code = strat["python_code"]
            existing.default_params_json = strat["default_params_json"]
            existing.description = strat["description"]
            existing.target_mode = strat["target_mode"]
            existing.is_builtin = True
            restored_count += 1
        else:
            new_strat = StrategyScript(
                name=strat["name"],
                description=strat["description"],
                target_mode=strat["target_mode"],
                python_code=strat["python_code"],
                default_params_json=strat["default_params_json"],
                is_builtin=True,
                is_deleted=False,
                created_at_utc=now_utc(),
            )
            db.add(new_strat)
            restored_count += 1

    db.commit()
    return {"status": "SUCCESS", "restored_count": restored_count, "message": f"Restored {restored_count} starter strategy templates."}


@router.delete("/backtests/{run_id}")
def delete_backtest_run(run_id: int, db: Session = Depends(get_db)):
    """Delete an individual backtest run from historical records."""
    run = db.query(BacktestRun).filter_by(id=run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Backtest run not found")
    db.delete(run)
    db.commit()
    return {"status": "SUCCESS", "message": f"Backtest run #{run_id} deleted"}


@router.post("/backtest")
async def execute_backtest(payload: BacktestRequestSchema, db: Session = Depends(get_db)):
    """Execute a unified $100 / PIPELINE_REPLAY backtest, save BacktestRun, and return full metrics."""
    code_to_run = payload.strategy_code
    strat_id = payload.strategy_id
    c_mode = (payload.combine_mode or "STRATEGY_ONLY").upper()
    if payload.test_mode.upper() == "PIPELINE_REPLAY" and c_mode == "STRATEGY_ONLY" and not code_to_run and not strat_id:
        c_mode = "AI_RULES_ONLY"

    if c_mode not in VALID_COMBINE_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid combine_mode '{c_mode}'.")

    if strat_id and not code_to_run:
        script = db.query(StrategyScript).filter_by(id=strat_id).first()
        if not script:
            raise HTTPException(status_code=404, detail="StrategyScript not found")
        code_to_run = script.python_code

    if c_mode != "AI_RULES_ONLY":
        if not code_to_run:
            raise HTTPException(status_code=400, detail="Must provide strategy_code or a valid strategy_id.")
        is_valid, msg, _ = validate_strategy_ast(code_to_run)
        if not is_valid:
            raise HTTPException(status_code=400, detail={"error": "AST_SECURITY_VIOLATION", "message": msg})

    resolved_symbol = resolve_broker_symbol(payload.symbol, db)

    if payload.bars_data:
        df = pd.DataFrame(payload.bars_data)
        if "time" in df.columns:
            df["time"] = pd.to_datetime(df["time"], utc=True)
    else:
        df = await fetch_mt5_ohlcv(
            resolved_symbol,
            payload.timeframe,
            payload.bars_count,
            date_from=payload.date_from,
            date_to=payload.date_to,
            use_cache_fallback=True,
        )
        if df is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "MT5_DATA_UNAVAILABLE",
                    "message": f"Could not fetch live or cached bars for '{resolved_symbol}' ({payload.timeframe}). Connect MT5 or upload CSV history.",
                },
            )

    try:
        bt = backtester
        common_kwargs = dict(
            strategy_code=code_to_run,
            symbol=resolved_symbol,
            df=df,
            timeframe=payload.timeframe,
            test_mode=payload.test_mode,
            combine_mode=c_mode,
            trade_mode=payload.trade_mode,
            strategy_params=payload.strategy_params,
            strategy_id=strat_id,
            risk_pct=payload.risk_pct,
            slippage_points=payload.slippage_points,
            commission_per_lot=payload.commission_per_lot,
            use_gemini_replay=payload.use_gemini_replay,
            gemini_max_calls=payload.gemini_max_calls,
            gate_config=payload.gate_config,
            strict_data_validation=payload.strict_data_validation,
            date_from=payload.date_from,
            date_to=payload.date_to,
            save_to_db=True,
        )
        if payload.walk_forward:
            return bt.run_walk_forward_backtest(**common_kwargs)
        return bt.run_backtest(**common_kwargs)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Backtest execution failed: {e}")
        raise HTTPException(status_code=500, detail=f"Backtest error: {str(e)}")


@router.post("/compare")
async def compare_backtest_modes(payload: CompareModesRequestSchema, db: Session = Depends(get_db)):
    """Run side-by-side comparison across combine_modes on identical OHLCV history."""
    code_to_run = payload.strategy_code
    if payload.strategy_id and not code_to_run:
        script = db.query(StrategyScript).filter_by(id=payload.strategy_id).first()
        if not script:
            raise HTTPException(status_code=404, detail="StrategyScript not found")
        code_to_run = script.python_code

    if code_to_run:
        is_valid, msg, _ = validate_strategy_ast(code_to_run)
        if not is_valid:
            raise HTTPException(status_code=400, detail={"error": "AST_SECURITY_VIOLATION", "message": msg})

    resolved_symbol = resolve_broker_symbol(payload.symbol, db)
    if payload.bars_data:
        df = pd.DataFrame(payload.bars_data)
        df["time"] = pd.to_datetime(df["time"], utc=True)
    else:
        df = await fetch_mt5_ohlcv(
            resolved_symbol, payload.timeframe, payload.bars_count,
            date_from=payload.date_from, date_to=payload.date_to, use_cache_fallback=True,
        )
        if df is None:
            raise HTTPException(status_code=400, detail="MT5/cached OHLCV data unavailable.")

    try:
        return backtester.compare_combine_modes(
            strategy_code=code_to_run,
            symbol=resolved_symbol,
            df=df,
            modes=payload.modes,
            timeframe=payload.timeframe,
            test_mode=payload.test_mode,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@router.post("/sweep")
async def parameter_sweep(payload: ParameterSweepRequestSchema, db: Session = Depends(get_db)):
    """Run a 70/30 IS/OOS parameter grid sweep and flag overfitting warnings."""
    code_to_run = payload.strategy_code
    if payload.strategy_id and not code_to_run:
        script = db.query(StrategyScript).filter_by(id=payload.strategy_id).first()
        if not script:
            raise HTTPException(status_code=404, detail="StrategyScript not found")
        code_to_run = script.python_code
    if not code_to_run:
        raise HTTPException(status_code=400, detail="Must provide strategy_code or strategy_id.")

    is_valid, msg, _ = validate_strategy_ast(code_to_run)
    if not is_valid:
        raise HTTPException(status_code=400, detail={"error": "AST_SECURITY_VIOLATION", "message": msg})

    resolved_symbol = resolve_broker_symbol(payload.symbol, db)
    if payload.bars_data:
        df = pd.DataFrame(payload.bars_data)
        df["time"] = pd.to_datetime(df["time"], utc=True)
    else:
        df = await fetch_mt5_ohlcv(
            resolved_symbol, payload.timeframe, payload.bars_count,
            date_from=payload.date_from, date_to=payload.date_to, use_cache_fallback=True,
        )
        if df is None:
            raise HTTPException(status_code=400, detail="MT5/cached OHLCV data unavailable.")

    try:
        return backtester.run_parameter_sweep(
            strategy_code=code_to_run,
            symbol=resolved_symbol,
            df=df,
            param_grid=payload.param_grid,
            max_combinations=min(payload.max_combinations, 36),
            timeframe=payload.timeframe,
            test_mode=payload.test_mode,
            combine_mode=payload.combine_mode,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@router.post("/upload-ohlcv")
def upload_ohlcv_history(payload: UploadOhlcvSchema, db: Session = Depends(get_db)):
    """Validate and cache real user-uploaded CSV/JSON OHLCV bars for offline backtesting."""
    resolved_symbol = resolve_broker_symbol(payload.symbol, db)
    if payload.csv_text:
        try:
            df = pd.read_csv(io.StringIO(payload.csv_text))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid CSV payload: {exc}")
    elif payload.bars_data:
        df = pd.DataFrame(payload.bars_data)
    else:
        raise HTTPException(status_code=400, detail="Provide csv_text or bars_data.")

    from backend.app.core.instruments import get_symbol_spec as get_core_spec
    core = get_core_spec(resolved_symbol)
    is_24_7 = bool(core and core.is_24_7)

    ok, issues, cleaned = validate_ohlcv_dataframe(
        df, timeframe=payload.timeframe, allow_auto_sort=False, is_24_7=is_24_7
    )
    if not ok or cleaned is None:
        raise HTTPException(status_code=400, detail={"error": "OHLCV_VALIDATION_FAILED", "issues": issues})

    saved_path = save_ohlcv_cache(resolved_symbol, payload.timeframe, cleaned)
    return {
        "status": "SUCCESS",
        "symbol": resolved_symbol,
        "timeframe": payload.timeframe.upper(),
        "bars_cached": len(cleaned),
        "start_utc": str(cleaned["time"].iloc[0]),
        "end_utc": str(cleaned["time"].iloc[-1]),
        "cache_file": saved_path.name,
    }


@router.get("/ohlcv-cache")
def get_ohlcv_cache_inventory():
    """List locally cached real OHLCV datasets available for offline backtesting."""
    return {"datasets": list_cached_ohlcv()}


@router.get("/backtests")
def list_backtests(
    symbol: Optional[str] = None,
    strategy_id: Optional[int] = None,
    limit: int = Query(50, le=200),
    db: Session = Depends(get_db),
):
    """List historical backtest runs."""
    query = db.query(BacktestRun)
    if symbol:
        resolved = resolve_broker_symbol(symbol, db)
        clean = resolved.rstrip("#")
        query = query.filter((BacktestRun.symbol == resolved) | (BacktestRun.symbol == clean) | (BacktestRun.symbol == f"{clean}#"))
    if strategy_id:
        query = query.filter(BacktestRun.strategy_id == strategy_id)

    runs = query.order_by(BacktestRun.created_at_utc.desc()).limit(limit).all()
    res = []
    for r in runs:
        res.append({
            "id": r.id,
            "strategy_id": r.strategy_id,
            "symbol": r.symbol,
            "timeframe": r.timeframe,
            "test_mode": r.test_mode,
            "combine_mode": getattr(r, "combine_mode", "STRATEGY_ONLY"),
            "replay_mode_label": getattr(r, "replay_mode_label", "deterministic"),
            "code_hash": getattr(r, "code_hash", None),
            "capital_usd": float(r.capital_usd),
            "total_trades": r.total_trades,
            "win_rate_pct": float(r.win_rate_pct),
            "gross_pnl_usd": float(r.gross_pnl_usd),
            "spread_cost_usd": float(r.spread_cost_usd),
            "swap_cost_usd": float(r.swap_cost_usd),
            "commission_cost_usd": float(r.commission_cost_usd),
            "net_pnl_usd": float(r.net_pnl_usd),
            "net_roi_pct": float(r.net_roi_pct),
            "max_dd_pct": float(r.max_dd_pct),
            "profit_factor": cap_profit_factor(r.profit_factor),
            "insufficient_evidence": int(r.total_trades or 0) < MIN_EVIDENCE_TRADES,
            "evidence_status": "INSUFFICIENT_EVIDENCE" if int(r.total_trades or 0) < MIN_EVIDENCE_TRADES else "SUFFICIENT",
            "gate_rejections": json.loads(r.gate_rejections_json) if getattr(r, "gate_rejections_json", None) else {},
            "walk_forward": json.loads(r.is_oos_summary_json) if getattr(r, "is_oos_summary_json", None) else None,
            "created_at_ist": to_ist_str(r.created_at_utc),
        })
    return res


# Pair Strategy Assignment Route (can also be called via /api/pairs/{symbol}/assign-strategy)
@router.post("/assign-pair/{symbol}")
def assign_strategy_to_pair(symbol: str, payload: AssignStrategySchema, db: Session = Depends(get_db)):
    """Assign scalp_strategy_id and/or swing_strategy_id to a TradingPairBot in MySQL."""
    sym = resolve_broker_symbol(symbol, db)
    pair = db.query(TradingPairBot).filter(
        (TradingPairBot.symbol == sym) | (TradingPairBot.symbol == f"{sym.rstrip('#')}#")
    ).first()
    if not pair:
        raise HTTPException(status_code=404, detail=f"TradingPairBot '{symbol}' not found")

    if payload.scalp_strategy_id is not None:
        if payload.scalp_strategy_id > 0:
            strat = db.query(StrategyScript).filter_by(id=payload.scalp_strategy_id).first()
            if not strat:
                raise HTTPException(status_code=404, detail=f"Strategy #{payload.scalp_strategy_id} not found")
            pair.scalp_strategy_id = payload.scalp_strategy_id
        else:
            pair.scalp_strategy_id = None

    if payload.swing_strategy_id is not None:
        if payload.swing_strategy_id > 0:
            strat = db.query(StrategyScript).filter_by(id=payload.swing_strategy_id).first()
            if not strat:
                raise HTTPException(status_code=404, detail=f"Strategy #{payload.swing_strategy_id} not found")
            pair.swing_strategy_id = payload.swing_strategy_id
        else:
            pair.swing_strategy_id = None

    if payload.mode:
        m = payload.mode.upper()
        if m == "SCALP":
            pair.scalp_enabled = True
            pair.swing_enabled = False
        elif m == "SWING":
            pair.scalp_enabled = False
            pair.swing_enabled = True
        elif m in ("BOTH", "ALL"):
            pair.scalp_enabled = True
            pair.swing_enabled = True

    from backend.app.db.models import AppSettings
    from backend.app.ai_brain.scheduler import scheduler

    st = db.query(AppSettings).filter_by(id=1).first()
    if st:
        if payload.planning_tf:
            if pair.scalp_enabled:
                st.scalp_planning_tf = payload.planning_tf
            if pair.swing_enabled:
                st.swing_planning_tf = payload.planning_tf
        if payload.execution_tf:
            if pair.scalp_enabled:
                st.scalp_execution_tf = payload.execution_tf
            if pair.swing_enabled:
                st.swing_execution_tf = payload.execution_tf

    db.commit()

    try:
        scheduler._sync_pair_schedules(db)
    except Exception:
        pass

    return {
        "status": "SUCCESS",
        "symbol": pair.symbol,
        "scalp_strategy_id": pair.scalp_strategy_id,
        "swing_strategy_id": pair.swing_strategy_id,
        "scalp_enabled": pair.scalp_enabled,
        "swing_enabled": pair.swing_enabled,
        "message": f"Strategies assigned to {pair.symbol} successfully.",
    }


class SaveSnapshotSchema(BaseModel):
    backtest_run_id: Optional[int] = None
    strategy_id: Optional[int] = None
    custom_label: str = Field(..., description="Custom label for strategy vault bookmark")
    symbol: str = "GOLD#"
    timeframe: str = "H1"
    test_mode: str = "ACCOUNT_100"
    strategy_code: str = Field(..., description="Snapshot of the strategy Python code")
    params: Optional[Dict[str, Any]] = None
    metrics: Dict[str, Any] = Field(..., description="PnL and KPI metrics dictionary")


@router.post("/save-snapshot")
def save_strategy_snapshot(payload: SaveSnapshotSchema, db: Session = Depends(get_db)):
    """Save/bookmark strategy with its tested backtest PnL metrics to MySQL vault."""
    m = payload.metrics
    record = None
    if payload.backtest_run_id:
        record = db.query(BacktestRun).filter_by(id=payload.backtest_run_id).first()

    if not record:
        record = BacktestRun(
            strategy_id=payload.strategy_id,
            symbol=resolve_broker_symbol(payload.symbol, db),
            timeframe=payload.timeframe,
            test_mode=payload.test_mode,
            capital_usd=Decimal(str(m.get("capital_usd", 100.0))),
            total_trades=int(m.get("total_trades", 0)),
            win_rate_pct=Decimal(str(m.get("win_rate_pct", 0.0))),
            gross_pnl_usd=Decimal(str(m.get("gross_pnl_usd", 0.0))),
            spread_cost_usd=Decimal(str(m.get("spread_cost_usd", 0.0))),
            swap_cost_usd=Decimal(str(m.get("swap_cost_usd", 0.0))),
            commission_cost_usd=Decimal(str(m.get("commission_cost_usd", 0.0))),
            net_pnl_usd=Decimal(str(m.get("net_pnl_usd", 0.0))),
            net_roi_pct=Decimal(str(m.get("net_roi_pct", 0.0))),
            max_dd_pct=Decimal(str(m.get("max_dd_pct", 0.0))),
            profit_factor=Decimal(str(m.get("profit_factor", 0.0))),
            trades_json=json.dumps(m.get("trades", [])),
            created_at_utc=now_utc(),
        )
        db.add(record)

    record.is_saved_bookmark = True
    record.custom_label = payload.custom_label
    record.strategy_code_snapshot = payload.strategy_code
    record.params_json = json.dumps(payload.params or {})
    if "profit_factor" in m:
        record.profit_factor = Decimal(str(m["profit_factor"]))

    db.commit()
    db.refresh(record)
    return {
        "status": "SUCCESS",
        "id": record.id,
        "custom_label": record.custom_label,
        "message": f"Strategy snapshot '{record.custom_label}' saved to PnL Vault.",
    }


@router.get("/saved-vault")
def list_saved_vault(db: Session = Depends(get_db)):
    """List all saved strategies and backtest PnL snapshots from MySQL vault.

    Strategies with <100 trades are marked INSUFFICIENT_EVIDENCE, cannot be ranked or promoted,
    and Profit Factor is strictly capped (never 99).
    """
    from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES, cap_profit_factor

    saved = db.query(BacktestRun).filter_by(is_saved_bookmark=True).order_by(BacktestRun.net_pnl_usd.desc()).all()
    res = []
    for r in saved:
        trades_n = int(r.total_trades or 0)
        insuff = trades_n < MIN_EVIDENCE_TRADES
        res.append({
            "id": r.id,
            "strategy_id": r.strategy_id,
            "custom_label": r.custom_label or f"Strategy Run #{r.id}",
            "symbol": r.symbol,
            "timeframe": r.timeframe,
            "test_mode": r.test_mode,
            "capital_usd": float(r.capital_usd),
            "total_trades": trades_n,
            "win_rate_pct": float(r.win_rate_pct),
            "net_pnl_usd": float(r.net_pnl_usd),
            "net_roi_pct": float(r.net_roi_pct),
            "profit_factor": cap_profit_factor(r.profit_factor),
            "max_dd_pct": float(r.max_dd_pct),
            "spread_cost_usd": float(r.spread_cost_usd),
            "swap_cost_usd": float(r.swap_cost_usd),
            "strategy_code_snapshot": r.strategy_code_snapshot,
            "params_json": r.params_json,
            "created_at_ist": to_ist_str(r.created_at_utc),
            "insufficient_evidence": insuff,
            "evidence_status": "INSUFFICIENT_EVIDENCE" if insuff else "SUFFICIENT",
            "can_promote": not insuff,
            "rank": None,
        })
    res.sort(key=lambda x: (1 if x["insufficient_evidence"] else 0, -x["net_pnl_usd"]))
    rank_n = 0
    for row in res:
        if not row["insufficient_evidence"]:
            rank_n += 1
            row["rank"] = rank_n
    return res


@router.delete("/saved-vault/{run_id}")
def delete_saved_vault_item(run_id: int, db: Session = Depends(get_db)):
    """Delete a saved strategy snapshot from the vault."""
    item = db.query(BacktestRun).filter_by(id=run_id, is_saved_bookmark=True).first()
    if not item:
        raise HTTPException(status_code=404, detail="Saved vault snapshot not found")
    item.is_saved_bookmark = False
    db.commit()
    return {"status": "SUCCESS", "message": f"Snapshot #{run_id} removed from vault"}


