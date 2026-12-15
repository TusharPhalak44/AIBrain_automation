"""Per-pair research memory & DSL-hash deduplication backed by strategy_research_log."""

from __future__ import annotations

from typing import Optional
from sqlalchemy.orm import Session

from backend.app.db.models import StrategyResearchLog


def is_dsl_hash_tested(db: Session, pair: str, tf: str, dsl_hash: str) -> bool:
    """Return True if (pair, tf, dsl_hash) already has a recorded trial."""
    if not dsl_hash:
        return False
    return (
        db.query(StrategyResearchLog.id)
        .filter(
            StrategyResearchLog.pair == pair,
            StrategyResearchLog.tf == tf,
            StrategyResearchLog.dsl_hash == dsl_hash,
        )
        .first()
        is not None
    )


def log_research_result(
    db: Session,
    *,
    pair: str,
    family: str,
    tf: str,
    dsl_hash: str,
    pf: float,
    expectancy: float,
    max_dd: float,
    trades: int,
    verdict: str,
    fail_reason: Optional[str] = None,
) -> StrategyResearchLog:
    """Persist a single factory trial result to strategy_research_log."""
    row = StrategyResearchLog(
        pair=pair,
        family=family,
        tf=tf,
        dsl_hash=dsl_hash,
        pf=float(pf or 0.0),
        expectancy=float(expectancy or 0.0),
        max_dd=float(max_dd or 0.0),
        trades=int(trades or 0),
        verdict=verdict,
        fail_reason=(fail_reason[:500] if fail_reason else None),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def build_pair_research_summary(db: Session, pair: str, limit: int = 20) -> str:
    """Return a compact per-pair summary of the last `limit` research trials for Gemini."""
    rows = (
        db.query(StrategyResearchLog)
        .filter(StrategyResearchLog.pair == pair)
        .order_by(StrategyResearchLog.id.desc())
        .limit(limit)
        .all()
    )
    if not rows:
        return f"No prior research trials recorded for {pair}."
    lines = [f"Last {len(rows)} research trials for {pair}:"]
    for r in rows:
        reason = f" ({r.fail_reason[:60]})" if r.fail_reason else ""
        lines.append(
            f"- {r.family} [{r.tf}] hash={r.dsl_hash[:8]}: {r.verdict} "
            f"PF={float(r.pf):.2f} Exp={float(r.expectancy):.2f} DD={float(r.max_dd):.1f}% n={r.trades}{reason}"
        )
    return "\n".join(lines)
