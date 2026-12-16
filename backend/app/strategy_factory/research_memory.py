"""Per-pair research memory & DSL-hash deduplication backed by strategy_research_log."""

from __future__ import annotations

from typing import Optional
from sqlalchemy.orm import Session

from backend.app.db.models import StrategyResearchLog


LEGACY_INVALID_VERDICT = "LEGACY_SESSION_BUG"


def is_dsl_hash_tested(db: Session, pair: str, tf: str, dsl_hash: str) -> bool:
    """Return True if (pair, tf, dsl_hash) already has a valid (non-legacy) recorded trial."""
    if not dsl_hash:
        return False
    return (
        db.query(StrategyResearchLog.id)
        .filter(
            StrategyResearchLog.pair == pair,
            StrategyResearchLog.tf == tf,
            StrategyResearchLog.dsl_hash == dsl_hash,
            StrategyResearchLog.verdict != LEGACY_INVALID_VERDICT,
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


def build_pair_research_summary(
    db: Session,
    pair: str,
    limit: int = 20,
    max_chars: int = 600,
) -> str:
    """Return a compact per-pair summary of the last `limit` research trials for Gemini (<= max_chars)."""
    rows = (
        db.query(StrategyResearchLog)
        .filter(
            StrategyResearchLog.pair == pair,
            StrategyResearchLog.verdict != LEGACY_INVALID_VERDICT,
        )
        .order_by(StrategyResearchLog.id.desc())
        .limit(limit)
        .all()
    )
    if not rows:
        return f"No prior research trials recorded for {pair}."
    lines = [f"Last {len(rows)} trials for {pair}:"]
    total_len = len(lines[0])
    for r in rows:
        reason_cap = 64 if str(r.verdict or "").upper() == "NO_SIGNALS" else 28
        reason = f" ({r.fail_reason[:reason_cap]})" if r.fail_reason else ""
        fam = str(r.family or "")[:20]
        h8 = str(r.dsl_hash or "")[:8]
        line = (
            f"- {fam}[{r.tf}] {h8} {r.verdict} "
            f"PF={float(r.pf):.2f} E={float(r.expectancy):.2f} DD={float(r.max_dd):.1f}% n={r.trades}{reason}"
        )
        if total_len + 1 + len(line) > max_chars:
            break
        lines.append(line)
        total_len += 1 + len(line)
    out = "\n".join(lines)
    return out[:max_chars]
