"""Strategy Wallet — Auto-DEMO lifecycle for passing Auto-Research strategies (LIVE stays manual).

Rules:
  - PASS -> save to `strategy_wallet` -> auto-enabled on DEMO with `min_lot_only=True`, `live_enabled=False`.
  - FAIL -> never added to wallet; discarded & logged with reason in `strategy_research_log`.
  - After >= 20 closed DEMO trades, auto-retire (`status='RETIRED'`, `demo_enabled=False`) if expectancy < 0.
  - LIVE promotion is NEVER automatic (`live_enabled` remains False unless promoted manually via PromotionManager).
"""

from __future__ import annotations

import json
import math
from decimal import Decimal
from typing import Any, Dict, List, Optional
from sqlalchemy import desc
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import StrategyWallet, TradeLedger

AUTO_RETIRE_MIN_DEMO_TRADES = 20
PROBATION_MIN_PF = 1.20
PROBATION_MAX_DD_PCT = 10.0


def is_probation_eligible(
    *,
    wf_pf: float,
    wf_exp_r: float,
    wf_dd_pct: float,
    fail_reasons: List[str],
) -> bool:
    """Return True if WF_OOS meets PF>=1.2, exp>0, DD<=10% and failed only the CI gate."""
    if float(wf_pf or 0.0) < PROBATION_MIN_PF:
        return False
    if float(wf_exp_r or 0.0) <= 0.0:
        return False
    if float(wf_dd_pct or 0.0) > PROBATION_MAX_DD_PCT:
        return False
    reasons = [str(r or "").upper() for r in (fail_reasons or []) if str(r or "").strip()]
    if not reasons:
        return False
    return all("CI_NOT_POSITIVE" in r for r in reasons)


def add_probation_strategy_to_wallet(
    db: Session,
    *,
    combination_id: Optional[int],
    proposal_id: Optional[int],
    symbol: str,
    timeframe: str,
    strategy_id: str,
    dsl_hash: str,
    name: str,
    spec_json: str,
    pf: float,
    expectancy_r: float,
    max_dd_pct: float,
    trades: int,
) -> StrategyWallet:
    """Add a WF_OOS positive-edge strategy (CI failed) as PROBATION: DEMO only, min lot, max 1 open trade, NEVER LIVE."""
    sym_u = str(symbol).strip().upper()
    tf_u = str(timeframe).strip().upper()
    try:
        spec_obj = json.loads(spec_json or "{}")
        if isinstance(spec_obj, dict):
            spec_obj["max_open_trades"] = 1
            spec_json = json.dumps(spec_obj)
    except Exception:
        pass

    existing = (
        db.query(StrategyWallet)
        .filter(
            StrategyWallet.symbol == sym_u,
            StrategyWallet.timeframe == tf_u,
            StrategyWallet.dsl_hash == dsl_hash,
        )
        .first()
    )
    now = now_utc()
    if existing is not None:
        if existing.status != "DEMO_ACTIVE":
            existing.status = "PROBATION"
            existing.demo_enabled = True
        existing.min_lot_only = True
        existing.live_enabled = False
        existing.backtest_pf = Decimal(f"{float(pf or 0.0):.4f}")
        existing.backtest_expectancy_r = Decimal(f"{float(expectancy_r or 0.0):.4f}")
        existing.backtest_max_dd_pct = Decimal(f"{float(max_dd_pct or 0.0):.4f}")
        existing.backtest_trades = int(trades or 0)
        existing.spec_json = spec_json or existing.spec_json
        existing.updated_at_utc = now
        db.commit()
        db.refresh(existing)
        return existing

    row = StrategyWallet(
        combination_id=combination_id,
        proposal_id=proposal_id,
        symbol=sym_u,
        timeframe=tf_u,
        strategy_id=str(strategy_id),
        dsl_hash=str(dsl_hash),
        name=str(name or f"{sym_u} {tf_u} {strategy_id}")[:120],
        spec_json=spec_json or "{}",
        status="PROBATION",
        demo_enabled=True,
        min_lot_only=True,
        live_enabled=False,  # NEVER LIVE
        backtest_pf=Decimal(f"{float(pf or 0.0):.4f}"),
        backtest_expectancy_r=Decimal(f"{float(expectancy_r or 0.0):.4f}"),
        backtest_max_dd_pct=Decimal(f"{float(max_dd_pct or 0.0):.4f}"),
        backtest_trades=int(trades or 0),
        demo_trades=0,
        demo_expectancy_r=Decimal("0.0000"),
        created_at_utc=now,
        updated_at_utc=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    _ensure_probation_lifecycle(db, combination_id)
    return row


def _ensure_probation_lifecycle(db: Session, combination_id: Optional[int]) -> None:
    """Ensure the latest lifecycle row is PROBATION so the live evaluator includes this wallet strategy."""
    if not combination_id:
        return
    try:
        from backend.app.db.models import CombinationLifecycle
        from backend.app.strategy_factory.promotion_manager import get_latest_lifecycle

        lc = get_latest_lifecycle(db, int(combination_id))
        if lc is not None and str(lc.status or "").upper() in ("DEMO", "PROBATION"):
            return
        db.add(
            CombinationLifecycle(
                combination_id=int(combination_id),
                status="PROBATION",
                reason="Wallet PROBATION restored for live DEMO evaluation",
            )
        )
        db.commit()
    except Exception:
        db.rollback()


def sync_probation_wallet_lifecycles(db: Session, symbol: Optional[str] = None) -> int:
    """Re-assert latest PROBATION lifecycle for wallet rows that are still on DEMO probation."""
    q = db.query(StrategyWallet).filter(StrategyWallet.status == "PROBATION", StrategyWallet.demo_enabled.is_(True))
    if symbol:
        base = str(symbol).rstrip("#").upper()
        q = q.filter(StrategyWallet.symbol.in_([symbol, base, f"{base}#"]))
    restored = 0
    for row in q.all():
        before = None
        try:
            from backend.app.strategy_factory.promotion_manager import get_combination_status
            before = get_combination_status(db, int(row.combination_id)) if row.combination_id else None
        except Exception:
            before = None
        _ensure_probation_lifecycle(db, row.combination_id)
        if before not in ("PROBATION", "DEMO"):
            restored += 1
    return restored


def add_passing_strategy_to_wallet(
    db: Session,
    *,
    combination_id: Optional[int],
    proposal_id: Optional[int],
    symbol: str,
    timeframe: str,
    strategy_id: str,
    dsl_hash: str,
    name: str,
    spec_json: str,
    pf: float,
    expectancy_r: float,
    max_dd_pct: float,
    trades: int,
) -> StrategyWallet:
    """Persist a passing strategy to StrategyWallet and auto-enable on DEMO at min lot (LIVE stays False)."""
    sym_u = str(symbol).strip().upper()
    tf_u = str(timeframe).strip().upper()
    existing = (
        db.query(StrategyWallet)
        .filter(
            StrategyWallet.symbol == sym_u,
            StrategyWallet.timeframe == tf_u,
            StrategyWallet.dsl_hash == dsl_hash,
        )
        .first()
    )
    now = now_utc()
    if existing is not None:
        existing.backtest_pf = Decimal(f"{float(pf or 0.0):.4f}")
        existing.backtest_expectancy_r = Decimal(f"{float(expectancy_r or 0.0):.4f}")
        existing.backtest_max_dd_pct = Decimal(f"{float(max_dd_pct or 0.0):.4f}")
        existing.backtest_trades = int(trades or 0)
        existing.updated_at_utc = now
        db.commit()
        db.refresh(existing)
        return existing

    row = StrategyWallet(
        combination_id=combination_id,
        proposal_id=proposal_id,
        symbol=sym_u,
        timeframe=tf_u,
        strategy_id=str(strategy_id),
        dsl_hash=str(dsl_hash),
        name=str(name or f"{sym_u} {tf_u} {strategy_id}")[:120],
        spec_json=spec_json or "{}",
        status="DEMO_ACTIVE",
        demo_enabled=True,
        min_lot_only=True,
        live_enabled=False,
        backtest_pf=Decimal(f"{float(pf or 0.0):.4f}"),
        backtest_expectancy_r=Decimal(f"{float(expectancy_r or 0.0):.4f}"),
        backtest_max_dd_pct=Decimal(f"{float(max_dd_pct or 0.0):.4f}"),
        backtest_trades=int(trades or 0),
        demo_trades=0,
        demo_expectancy_r=Decimal("0.0000"),
        created_at_utc=now,
        updated_at_utc=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def evaluate_wallet_demo_retirement(
    db: Session,
    *,
    min_demo_trades: int = AUTO_RETIRE_MIN_DEMO_TRADES,
) -> Dict[str, Any]:
    """Refresh DEMO trade counts/expectancy for active & PROBATION wallet entries.

    - PROBATION -> DEMO_ACTIVE (PASS on DEMO, never LIVE) when live+OOS 95% CI lower bound > 0.
    - DEMO_ACTIVE / PROBATION -> RETIRED after >=20 closed DEMO trades with expectancy < 0.
    """
    active_rows = (
        db.query(StrategyWallet)
        .filter(StrategyWallet.status.in_(["DEMO_ACTIVE", "DEMO_PAUSED", "PROBATION"]))
        .all()
    )
    retired: List[Dict[str, Any]] = []
    promoted: List[Dict[str, Any]] = []
    now = now_utc()
    for row in active_rows:
        if not row.combination_id:
            continue
        closed = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.combination_id == row.combination_id,
                TradeLedger.account_type == "DEMO",
                TradeLedger.status == "CLOSED",
                TradeLedger.r_multiple.isnot(None),
            )
            .all()
        )
        n = len(closed)
        r_vals = [float(t.r_multiple) for t in closed]
        exp_r = (sum(r_vals) / n) if n > 0 else 0.0
        row.demo_trades = n
        row.demo_expectancy_r = Decimal(f"{exp_r:.4f}")
        row.live_enabled = False
        row.updated_at_utc = now

        if n >= int(min_demo_trades) and exp_r < 0.0:
            row.status = "RETIRED"
            row.demo_enabled = False
            row.retire_reason = f"AUTO_RETIRED: DEMO expectancy {exp_r:+.4f}R < 0 over {n} trades"
            retired.append(
                {
                    "wallet_id": row.id,
                    "combination_id": row.combination_id,
                    "symbol": row.symbol,
                    "timeframe": row.timeframe,
                    "demo_trades": n,
                    "demo_expectancy_r": round(exp_r, 4),
                    "reason": row.retire_reason,
                }
            )
        elif row.status == "PROBATION" and n >= 10 and exp_r > 0.0:
            # Combined live DEMO + backtest WF_OOS mean & conservative 95% CI lower bound
            oos_n = max(0, int(row.backtest_trades or 0))
            oos_exp = float(row.backtest_expectancy_r or 0.0)
            tot_n = n + oos_n
            comb_mean = ((exp_r * n) + (oos_exp * oos_n)) / max(1, tot_n)
            var = sum((x - exp_r) ** 2 for x in r_vals) / max(1, n - 1) if n > 1 else 1.0
            se = math.sqrt(max(var, 0.25) / max(1, tot_n))
            ci_low = comb_mean - 1.96 * se
            if ci_low > 0.0:
                row.status = "DEMO_ACTIVE"
                row.demo_enabled = True
                row.live_enabled = False  # NEVER LIVE
                promoted.append(
                    {
                        "wallet_id": row.id,
                        "combination_id": row.combination_id,
                        "symbol": row.symbol,
                        "timeframe": row.timeframe,
                        "demo_trades": n,
                        "combined_ci_low": round(ci_low, 4),
                    }
                )
    if active_rows:
        db.commit()
    return {
        "checked": len(active_rows),
        "retired_count": len(retired),
        "retired": retired,
        "promoted_count": len(promoted),
        "promoted": promoted,
    }


def serialize_wallet_row(r: StrategyWallet) -> Dict[str, Any]:
    return {
        "id": r.id,
        "combination_id": r.combination_id,
        "proposal_id": r.proposal_id,
        "symbol": r.symbol,
        "timeframe": r.timeframe,
        "strategy_id": r.strategy_id,
        "dsl_hash": r.dsl_hash,
        "name": r.name,
        "status": r.status,
        "demo_enabled": bool(r.demo_enabled),
        "min_lot_only": bool(r.min_lot_only),
        "max_open_trades": 1 if r.status == "PROBATION" else None,
        "live_enabled": False,  # LIVE promotion stays strictly manual
        "backtest_pf": float(r.backtest_pf or 0.0),
        "backtest_expectancy_r": float(r.backtest_expectancy_r or 0.0),
        "backtest_max_dd_pct": float(r.backtest_max_dd_pct or 0.0),
        "backtest_trades": int(r.backtest_trades or 0),
        "demo_trades": int(r.demo_trades or 0),
        "demo_expectancy_r": float(r.demo_expectancy_r or 0.0),
        "retire_reason": r.retire_reason,
        "created_at_utc": r.created_at_utc.isoformat() if r.created_at_utc else None,
        "updated_at_utc": r.updated_at_utc.isoformat() if r.updated_at_utc else None,
    }


def list_wallet_entries(db: Session, *, limit: int = 100) -> List[Dict[str, Any]]:
    rows = db.query(StrategyWallet).order_by(desc(StrategyWallet.id)).limit(limit).all()
    return [serialize_wallet_row(r) for r in rows]
