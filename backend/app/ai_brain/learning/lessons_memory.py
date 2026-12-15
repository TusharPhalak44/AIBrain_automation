"""Validated Lessons Memory & Nearest-Neighbor Few-Shot Retrieval (AIBrain V4 Phase 3.8).

"Training the AI" in AIBrain V4 means:
  (a) Deterministic statistical learning on stored trades (`pattern_miner` + `lifecycle_manager`)
  (b) Validated lessons/rules injected into the Gemini prompt (top-K <= 8, token-budgeted, expiring when decayed)
  (c) Nearest-neighbor retrieval of up to 3 similar past closed trades as few-shot context

Gemini is NEVER fine-tuned, and `GateChain` enforces LIVE learned rules deterministically
regardless of what Gemini outputs.
"""

from __future__ import annotations

from datetime import timedelta, timezone
import json
import logging
from typing import Any, Dict, List, Optional
import numpy as np
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import LearnedPairRule, TradeFeature, ValidatedLesson

logger = logging.getLogger(__name__)

NUMERIC_SIMILARITY_COLS = (
    "entry_hour_utc",
    "weekday",
    "atr_percentile",
    "spread_pct_of_sl",
    "sl_atr_mult",
    "planned_rr",
    "adr_used_pct",
    "dealing_range_pct",
)


def sync_lessons_from_rules(
    db: Session,
    default_ttl_days: int = 30,
) -> Dict[str, int]:
    """
    Synchronize `validated_lessons` with `learned_pair_rules`:
    - Create/refresh ACTIVE lessons for LIVE/LOCKED rules.
    - Expire/retire lessons whose backing rule became DEPRECATED/RETIRED or whose TTL elapsed.
    """
    now = now_utc()
    rules = db.query(LearnedPairRule).all()
    by_code = {r.rule_code: r for r in rules}

    created = 0
    updated = 0
    expired = 0

    for r in rules:
        if r.status in ("LIVE", "LOCKED"):
            existing = db.query(ValidatedLesson).filter_by(rule_code=r.rule_code).first()
            stats = {
                "status": r.status,
                "shadow_occurrences": int(getattr(r, "shadow_occurrences", 0) or 0),
                "shadow_benefit_r": float(getattr(r, "shadow_benefit_r", 0.0) or 0.0),
                "net_r_delta": float(r.net_r_delta or 0.0),
                "winners_preserved_pct": float(r.winners_preserved_pct or 100.0),
                "fdr_q_value": float(r.fdr_q_value) if getattr(r, "fdr_q_value", None) is not None else None,
            }
            lesson_text = (
                f"[{r.symbol} {r.mode}] Rule {r.rule_code}: Avoid setups matching {r.condition_json} "
                f"(validated delta {stats['net_r_delta']:+.2f}R, shadow benefit {stats['shadow_benefit_r']:+.2f}R)."
            )
            if existing is None:
                db.add(
                    ValidatedLesson(
                        rule_code=r.rule_code,
                        symbol=r.symbol,
                        mode=r.mode,
                        regime="ALL",
                        lesson_text=lesson_text,
                        evidence_ids_json=r.origin_loss_ids_json or "[]",
                        stats_json=json.dumps(stats),
                        status="ACTIVE",
                        expires_at_utc=now + timedelta(days=default_ttl_days),
                        created_at_utc=now,
                        updated_at_utc=now,
                    )
                )
                created += 1
            else:
                existing.lesson_text = lesson_text
                existing.stats_json = json.dumps(stats)
                existing.status = "ACTIVE"
                existing.expires_at_utc = now + timedelta(days=default_ttl_days)
                existing.updated_at_utc = now
                updated += 1

    # Expire lessons whose backing rule is deprecated/retired or past expires_at_utc
    for les in db.query(ValidatedLesson).filter_by(status="ACTIVE").all():
        r = by_code.get(les.rule_code)
        exp_dt = les.expires_at_utc
        if exp_dt is not None and exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if r is None or r.status in ("DEPRECATED", "RETIRED"):
            les.status = "EXPIRED"
            les.updated_at_utc = now
            expired += 1
        elif exp_dt is not None and now > exp_dt:
            les.status = "EXPIRED"
            les.updated_at_utc = now
            expired += 1

    db.commit()
    return {"created": created, "updated": updated, "expired": expired}


def retrieve_similar_past_trades(
    db: Session,
    *,
    symbol: str,
    mode: str,
    current_features: Dict[str, Any],
    max_neighbors: int = 3,
) -> List[Dict[str, Any]]:
    """
    Retrieve up to `max_neighbors` (default 3) nearest-neighbor past closed trades on
    standardized pre-entry feature vectors, returning their pre-entry context + realized outcome
    as few-shot context for Gemini.
    """
    base_sym = symbol.rstrip("#").upper()
    rows = (
        db.query(TradeFeature)
        .filter(
            TradeFeature.status == "TAKEN",
            TradeFeature.realized_r.isnot(None),
        )
        .order_by(TradeFeature.entry_time_utc.desc())
        .limit(400)
        .all()
    )
    same_sym = [
        r for r in rows
        if r.symbol.rstrip("#").upper() == base_sym and (r.mode or "").upper() == mode.upper()
    ]
    if not same_sym:
        same_sym = [r for r in rows if r.symbol.rstrip("#").upper() == base_sym]
    if not same_sym:
        return []

    mat = np.array(
        [[float(getattr(r, col, 0.0) or 0.0) for col in NUMERIC_SIMILARITY_COLS] for r in same_sym],
        dtype=float,
    )
    query_vec = np.array(
        [float(current_features.get(col, 0.0) or 0.0) for col in NUMERIC_SIMILARITY_COLS],
        dtype=float,
    )
    mu = np.mean(mat, axis=0)
    sigma = np.std(mat, axis=0)
    sigma = np.where(sigma < 1e-6, 1.0, sigma)

    z_mat = (mat - mu) / sigma
    z_q = (query_vec - mu) / sigma

    # Add small categorical mismatch penalty for session / htf_consensus / direction
    dists = np.linalg.norm(z_mat - z_q, axis=1)
    q_sess = str(current_features.get("session", "")).upper()
    q_htf = str(current_features.get("htf_consensus", "")).upper()
    for idx, r in enumerate(same_sym):
        if q_sess and (r.session or "").upper() != q_sess:
            dists[idx] += 0.5
        if q_htf and (r.htf_consensus or "").upper() != q_htf:
            dists[idx] += 0.5

    top_idx = np.argsort(dists)[: max(1, int(max_neighbors))]
    out: List[Dict[str, Any]] = []
    for idx in top_idx:
        r = same_sym[int(idx)]
        out.append({
            "feature_id": r.id,
            "symbol": r.symbol,
            "mode": r.mode,
            "direction": r.direction,
            "session": r.session,
            "htf_consensus": r.htf_consensus,
            "planned_rr": float(r.planned_rr or 0.0),
            "adr_used_pct": float(r.adr_used_pct or 0.0),
            "realized_r": float(r.realized_r or 0.0),
            "exit_reason": r.exit_reason or "CLOSED",
            "distance": round(float(dists[int(idx)]), 3),
        })
    return out


def get_prompt_learning_context(
    db: Session,
    *,
    symbol: str,
    mode: str,
    current_features: Optional[Dict[str, Any]] = None,
    max_lessons: int = 8,
    max_neighbors: int = 3,
    max_chars: int = 1800,
) -> Dict[str, Any]:
    """
    Build token-budgeted prompt injection block containing:
    - At most `max_lessons` (default 8) ACTIVE validated lessons for `(symbol, mode)`
    - Up to `max_neighbors` (default 3) nearest-neighbor past closed trades with outcomes
    """
    now = now_utc()
    base_sym = symbol.rstrip("#").upper()
    mode_u = (mode or "SCALP").upper()

    all_active = (
        db.query(ValidatedLesson)
        .filter_by(status="ACTIVE")
        .order_by(ValidatedLesson.updated_at_utc.desc())
        .all()
    )
    selected_lessons: List[Dict[str, Any]] = []
    for les in all_active:
        if les.symbol.rstrip("#").upper() not in (base_sym, "ALL"):
            continue
        if (les.mode or "").upper() not in (mode_u, "ALL", "BOTH"):
            continue
        exp_dt = les.expires_at_utc
        if exp_dt is not None:
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if now > exp_dt:
                continue
        selected_lessons.append({
            "rule_code": les.rule_code,
            "lesson_text": les.lesson_text,
            "stats": json.loads(les.stats_json) if les.stats_json else {},
        })
        if len(selected_lessons) >= max_lessons:
            break

    neighbors = (
        retrieve_similar_past_trades(
            db,
            symbol=symbol,
            mode=mode_u,
            current_features=current_features or {},
            max_neighbors=max_neighbors,
        )
        if current_features is not None
        else []
    )

    lines: List[str] = []
    if selected_lessons:
        lines.append("VALIDATED STATISTICAL LESSONS (Deterministically enforced in GateChain):")
        for l_item in selected_lessons:
            lines.append(f"- {l_item['lesson_text']}")
    if neighbors:
        lines.append("SIMILAR PAST TRADES (Nearest-Neighbor Pre-Entry Few-Shot Context):")
        for nb in neighbors:
            lines.append(
                f"- {nb['symbol']} {nb['mode']} {nb['direction']} [{nb['session']}, HTF={nb['htf_consensus']}, "
                f"ADR={nb['adr_used_pct']:.0f}%, RR={nb['planned_rr']:.2f}] -> {nb['realized_r']:+.2f}R ({nb['exit_reason']})"
            )

    prompt_block = "\n".join(lines)
    if len(prompt_block) > max_chars:
        prompt_block = prompt_block[: max_chars - 15] + "\n...[truncated]"

    return {
        "lessons": selected_lessons,
        "similar_trades": neighbors,
        "prompt_block": prompt_block,
    }
