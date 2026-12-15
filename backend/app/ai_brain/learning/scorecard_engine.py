"""Rolling Scorecards, Bounded Adaptive Risk & Live Edge Gate (AIBrain V4 Phase 3.6).

HONESTY & SAFETY INVARIANTS:
- Never claim or imply "profitable". Always report rolling expectancy in R with a
  bootstrap 95% confidence interval (`[ci_low, ci_high]`) and sample count `n`.
- Adaptive risk multiplier is strictly bounded in `[0.25, 1.0]`:
  it may ONLY REDUCE risk on underperforming/uncertain cells, NEVER increase above
  the user's configured risk or the hard $50 per-trade risk cap.
- Cells with statistically negative upper CI (`ci_high < 0` and `n >= min_trades`)
  are marked `PAUSED` (still shadow-logged so they can recover).
- `live_edge_gate` (default ON in AppSettings): if overall rolling expectancy lower CI
  bound `<= 0` (no proven statistical edge yet), shows "No proven edge yet — PAPER
  trading recommended" and blocks LIVE AUTO execution unless the operator explicitly
  records a typed confirmation override (`"OVERRIDE EDGE GATE"`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, TradeFeature

logger = logging.getLogger(__name__)

MIN_RISK_MULTIPLIER = 0.25
MAX_RISK_MULTIPLIER = 1.00
LIVE_EDGE_OVERRIDE_PHRASE = "OVERRIDE EDGE GATE"

# Evidence rules (review fix):
#  - Edge / risk decisions use FORWARD trades only. Backtest rows are in-sample and must never unlock LIVE AUTO.
#  - A PAUSED cell keeps logging its setups as BLOCKED/SCORECARD_PAUSED shadow rows; their would_have_r counts as
#    evidence so a paused cell can actually recover (otherwise its rolling window freezes and it stays paused forever).
FORWARD_SOURCES = ("LIVE", "PAPER")
PAUSED_SHADOW_GATE = "SCORECARD_PAUSED"


def _cell_evidence_filter():
    return or_(
        and_(
            TradeFeature.status == "TAKEN",
            TradeFeature.source.in_(FORWARD_SOURCES),
            TradeFeature.realized_r.isnot(None),
        ),
        and_(
            TradeFeature.status == "BLOCKED",
            TradeFeature.blocked_by_gate == PAUSED_SHADOW_GATE,
            TradeFeature.would_have_r.isnot(None),
        ),
    )


def _row_outcome_r(r: TradeFeature) -> Optional[float]:
    if r.status == "TAKEN" and r.realized_r is not None:
        return float(r.realized_r)
    if r.status == "BLOCKED" and r.would_have_r is not None:
        return float(r.would_have_r)
    return None


def _bootstrap_mean_ci(
    values: np.ndarray,
    rng: np.random.Generator,
    n_boot: int = 400,
    alpha: float = 0.05,
) -> Tuple[float, float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0, 0.0
    mean_v = float(np.mean(values))
    if n < 3:
        return round(mean_v, 4), round(mean_v - 1.0, 4), round(mean_v + 1.0, 4)
    idx = rng.integers(0, n, size=(n_boot, n))
    means = np.mean(values[idx], axis=1)
    lo = float(np.quantile(means, alpha / 2.0))
    hi = float(np.quantile(means, 1.0 - alpha / 2.0))
    return round(mean_v, 4), round(lo, 4), round(hi, 4)


def compute_adaptive_risk_multiplier(
    expectancy_r: float,
    ci_low: float,
    ci_high: float,
    trade_count: int,
    min_trades: int = 15,
) -> Tuple[float, str]:
    """
    Bounded adaptive risk policy in [0.25, 1.0]:
    - Insufficient sample (`trade_count < min_trades`): neutral conservative `0.75` (never > 1.0).
    - Proven positive edge (`ci_low > 0`): full configured risk `1.00`.
    - Uncertain positive (`expectancy_r >= 0`, `ci_low <= 0`): `0.75`.
    - Mild negative (`expectancy_r < 0`, `ci_high >= 0`): `0.50`.
    - Significantly negative (`ci_high < 0`): `0.25` and cell status `PAUSED`.
    """
    if trade_count < min_trades:
        return 0.75, "INSUFFICIENT_SAMPLE"
    if ci_low > 0.0:
        mult = 1.00
        status = "PROVEN_POSITIVE"
    elif expectancy_r >= 0.0:
        mult = 0.75
        status = "UNCERTAIN"
    elif ci_high >= 0.0:
        mult = 0.50
        status = "WEAK_NEGATIVE"
    else:
        mult = 0.25
        status = "PAUSED"
    # Hard safety clamp: NEVER < 0.25 or > 1.00
    mult = max(MIN_RISK_MULTIPLIER, min(MAX_RISK_MULTIPLIER, float(mult)))
    return round(mult, 2), status


def compute_scorecards(
    db: Session,
    *,
    min_trades: int = 15,
    window: int = 200,
    seed: int = 42,
) -> List[Dict[str, Any]]:
    """Compute rolling expectancy ± 95% CI scorecards per (strategy_id, symbol, mode, session, regime, direction)."""
    rng = np.random.default_rng(int(seed))
    rows = (
        db.query(TradeFeature)
        .filter(_cell_evidence_filter())
        .order_by(TradeFeature.entry_time_utc.desc())
        .limit(max(window * 10, 2000))
        .all()
    )

    buckets: Dict[Tuple[Optional[int], str, str, str, str, str], List[float]] = {}
    for r in rows:
        strat_ids: List[Optional[int]] = [None]
        if r.strategy_ids_json:
            try:
                parsed = json.loads(r.strategy_ids_json)
                if isinstance(parsed, list) and parsed:
                    strat_ids = [int(x) for x in parsed if x is not None]
            except Exception:
                pass
        for sid in strat_ids:
            key = (
                sid,
                r.symbol,
                (r.mode or "SCALP").upper(),
                (r.session or "UNKNOWN").upper(),
                (r.regime or "UNKNOWN").upper(),
                (r.direction or "BUY").upper(),
            )
            arr_list = buckets.setdefault(key, [])
            r_out = _row_outcome_r(r)
            if r_out is not None and len(arr_list) < window:
                arr_list.append(r_out)

    cards: List[Dict[str, Any]] = []
    for (sid, sym, mode, sess, reg, direction), r_vals in buckets.items():
        arr = np.array(r_vals, dtype=float)
        exp_r, ci_lo, ci_hi = _bootstrap_mean_ci(arr, rng=rng)
        wr = round(float(np.mean(arr > 0) * 100.0), 2) if len(arr) else 0.0
        mult, status = compute_adaptive_risk_multiplier(exp_r, ci_lo, ci_hi, len(arr), min_trades=min_trades)
        cards.append({
            "strategy_id": sid,
            "symbol": sym,
            "mode": mode,
            "session": sess,
            "regime": reg,
            "direction": direction,
            "trades": len(arr),
            "win_rate_pct": wr,
            "expectancy_r": exp_r,
            "ci_low": ci_lo,
            "ci_high": ci_hi,
            "net_r": round(float(np.sum(arr)), 2),
            "risk_multiplier": mult,
            "cell_status": status,
            "paused": status == "PAUSED",
        })

    cards.sort(key=lambda c: (-c["trades"], -c["expectancy_r"]))
    return cards


def get_strategy_expectancy_map(db: Session, min_trades: int = 15) -> Dict[int, float]:
    """Return rolling expectancy map per strategy_id for StrategyArbiter priority ranking."""
    cards = compute_scorecards(db, min_trades=min_trades)
    agg: Dict[int, Tuple[float, int]] = {}
    for c in cards:
        sid = c["strategy_id"]
        if sid is None:
            continue
        prev_sum, prev_n = agg.get(sid, (0.0, 0))
        agg[sid] = (prev_sum + c["net_r"], prev_n + c["trades"])
    return {
        sid: round(tot_r / n, 4)
        for sid, (tot_r, n) in agg.items()
        if n >= min_trades
    }


def get_cell_risk_multiplier(
    db: Session,
    *,
    symbol: str,
    mode: str,
    session: str,
    direction: str,
    strategy_id: Optional[int] = None,
    min_trades: int = 15,
    seed: int = 42,
) -> Dict[str, Any]:
    """Look up bounded [0.25, 1.0] adaptive risk multiplier & pause status for a specific trade cell."""
    rng = np.random.default_rng(int(seed))
    base_sym = symbol.rstrip("#").upper()
    rows = (
        db.query(TradeFeature)
        .filter(
            _cell_evidence_filter(),
            TradeFeature.mode == mode.upper(),
            TradeFeature.direction == direction.upper(),
        )
        .order_by(TradeFeature.entry_time_utc.desc())
        .limit(300)
        .all()
    )
    matched_r: List[float] = []
    for r in rows:
        if r.symbol.rstrip("#").upper() != base_sym:
            continue
        if session and (r.session or "").upper() != session.upper():
            continue
        if strategy_id is not None:
            sids = []
            try:
                sids = json.loads(r.strategy_ids_json) if r.strategy_ids_json else []
            except Exception:
                sids = []
            if strategy_id not in sids:
                continue
        r_out = _row_outcome_r(r)
        if r_out is not None:
            matched_r.append(r_out)

    if len(matched_r) < min_trades:
        return {
            # Unproven cells get the documented conservative 0.75 (same as compute_adaptive_risk_multiplier),
            # never MORE risk than a cell that has an uncertain-positive record.
            "multiplier": 0.75,
            "status": "INSUFFICIENT_SAMPLE",
            "paused": False,
            "trades": len(matched_r),
            "expectancy_r": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
        }

    arr = np.array(matched_r, dtype=float)
    exp_r, ci_lo, ci_hi = _bootstrap_mean_ci(arr, rng=rng)
    mult, status = compute_adaptive_risk_multiplier(exp_r, ci_lo, ci_hi, len(arr), min_trades=min_trades)
    return {
        "multiplier": mult,
        "status": status,
        "paused": status == "PAUSED",
        "trades": len(arr),
        "expectancy_r": exp_r,
        "ci_low": ci_lo,
        "ci_high": ci_hi,
    }


def compute_global_edge_summary(
    db: Session,
    *,
    min_trades: int = 20,
    window: int = 300,
    seed: int = 42,
) -> Dict[str, Any]:
    """Compute overall rolling expectancy ± 95% CI and honest edge status."""
    rng = np.random.default_rng(int(seed))
    rows = (
        db.query(TradeFeature)
        .filter(
            TradeFeature.status == "TAKEN",
            TradeFeature.source.in_(FORWARD_SOURCES),
            TradeFeature.realized_r.isnot(None),
        )
        .order_by(TradeFeature.entry_time_utc.desc())
        .limit(window)
        .all()
    )
    n = len(rows)
    if n == 0:
        return {
            "trades": 0,
            "min_trades_required": min_trades,
            "win_rate_pct": 0.0,
            "expectancy_r": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "net_r": 0.0,
            "has_proven_edge": False,
            "banner": "No proven edge yet — PAPER trading recommended (0 resolved trades).",
        }

    arr = np.array([float(r.realized_r) for r in rows], dtype=float)
    exp_r, ci_lo, ci_hi = _bootstrap_mean_ci(arr, rng=rng)
    wr = round(float(np.mean(arr > 0) * 100.0), 2)
    has_edge = bool(n >= min_trades and ci_lo > 0.0)
    if has_edge:
        banner = (
            f"Statistically positive rolling edge measured over {n} trades: "
            f"{exp_r:+.3f}R (95% CI [{ci_lo:+.3f}R, {ci_hi:+.3f}R]). Monitor continuously; past edge can decay."
        )
    else:
        banner = (
            f"No proven edge yet — PAPER trading recommended "
            f"(n={n}, expectancy={exp_r:+.3f}R, 95% CI [{ci_lo:+.3f}R, {ci_hi:+.3f}R])."
        )
    return {
        "trades": n,
        "min_trades_required": min_trades,
        "win_rate_pct": wr,
        "expectancy_r": exp_r,
        "ci_low": ci_lo,
        "ci_high": ci_hi,
        "net_r": round(float(np.sum(arr)), 2),
        "has_proven_edge": has_edge,
        "banner": banner,
    }


def check_live_edge_gate(
    db: Session,
    *,
    account_type: str,
    execution_mode: str,
    now_dt: Optional[datetime] = None,
    min_trades: int = 20,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    Phase 3.6 `live_edge_gate` (default ON):
    Blocks LIVE AUTO execution when overall rolling expectancy lower CI bound <= 0,
    UNLESS an explicit operator typed-confirmation override is currently active.
    Never blocks DEMO, PAPER, COPILOT, or MONITOR.
    """
    now = now_dt or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    st = db.query(AppSettings).filter_by(id=1).first()
    gate_enabled = bool(getattr(st, "live_edge_gate_enabled", True)) if st else True
    summary = compute_global_edge_summary(db, min_trades=min_trades, seed=seed)

    if account_type.upper() != "LIVE" or execution_mode.upper() != "AUTO":
        return {
            "allowed": True,
            "gate_enabled": gate_enabled,
            "override_active": False,
            "reason": "Edge gate applies only to LIVE AUTO mode.",
            "edge_summary": summary,
        }

    if not gate_enabled:
        return {
            "allowed": True,
            "gate_enabled": False,
            "override_active": False,
            "reason": "live_edge_gate disabled in settings.",
            "edge_summary": summary,
        }

    # Plan Section 9 (V5 Phase 5): LIVE AUTO requires at least one combination in LIVE_SMALL or LIVE status
    from backend.app.strategy_factory.promotion_manager import get_active_live_combinations

    active_live_combos = get_active_live_combinations(db)
    live_combo_count = len(active_live_combos)

    if summary["has_proven_edge"] and live_combo_count >= 1:
        return {
            "allowed": True,
            "gate_enabled": True,
            "override_active": False,
            "live_combinations_count": live_combo_count,
            "reason": (
                f"Rolling expectancy 95% CI lower bound is strictly positive and "
                f"{live_combo_count} combination(s) are approved in LIVE_SMALL/LIVE."
            ),
            "edge_summary": summary,
        }

    # Check active typed-confirmation override (and auto-expire + alert if past deadline!)
    override_until = getattr(st, "live_edge_gate_override_until_utc", None) if st else None
    override_expired_now = False
    if override_until is not None:
        if override_until.tzinfo is None:
            override_until = override_until.replace(tzinfo=timezone.utc)
        if now <= override_until:
            return {
                "allowed": True,
                "gate_enabled": True,
                "override_active": True,
                "live_combinations_count": live_combo_count,
                "override_until_utc": override_until.isoformat(),
                "override_approved_by": getattr(st, "live_edge_gate_override_approved_by", None),
                "reason": f"Explicit operator edge-gate override active until {override_until.isoformat()}.",
                "edge_summary": summary,
            }
        # Override has expired: auto-clear, log SystemHealthEvent, and send Telegram expiry alert!
        prev_approver = getattr(st, "live_edge_gate_override_approved_by", None)
        prev_reason = getattr(st, "live_edge_gate_override_reason", None)
        st.live_edge_gate_override_until_utc = None
        override_expired_now = True
        try:
            from backend.app.db.models import SystemHealthEvent

            db.add(
                SystemHealthEvent(
                    component="LIVE_EDGE_GATE",
                    severity="INFO",
                    title="LIVE_EDGE_GATE_OVERRIDE_EXPIRED",
                    details_json=json.dumps(
                        {
                            "expired_at_utc": override_until.isoformat(),
                            "detected_at_utc": now.isoformat(),
                            "approved_by": prev_approver,
                            "reason": prev_reason,
                        }
                    ),
                    event_time_utc=now,
                )
            )
            db.commit()
        except Exception as exc:
            logger.debug(f"Override expiry event log note: {exc}")
        try:
            from backend.app.ai_brain.telegram_notifier import telegram_notifier

            telegram_notifier.dispatch_fire_and_forget(
                html_message=(
                    f"ℹ️ <b>LIVE EDGE GATE OVERRIDE EXPIRED</b>\n"
                    f"• Approved By: <code>{prev_approver or 'OPERATOR'}</code>\n"
                    f"• Expired At (UTC): <code>{override_until.isoformat()}</code>\n"
                    f"• LIVE AUTO is now gated again until edge & LIVE_SMALL/LIVE combination criteria are met."
                ),
                category="SYSTEM",
                event_key=f"LIVE_EDGE_OVERRIDE_EXPIRED:{override_until.isoformat()}",
                ttl_seconds=300.0,
            )
        except Exception as exc:
            logger.debug(f"Override expiry Telegram alert note: {exc}")

    if summary["has_proven_edge"] and live_combo_count == 0:
        return {
            "allowed": False,
            "gate_enabled": True,
            "override_active": False,
            "override_expired": override_expired_now,
            "live_combinations_count": 0,
            "status_code": "LIVE_EDGE_GATE_NO_LIVE_COMBINATION",
            "reason": (
                "LIVE_EDGE_GATE_BLOCKED: AUTO on LIVE requires at least one combination manually approved "
                "in LIVE_SMALL or LIVE status (currently 0)."
            ),
            "edge_summary": summary,
        }

    return {
        "allowed": False,
        "gate_enabled": True,
        "override_active": False,
        "override_expired": override_expired_now,
        "live_combinations_count": live_combo_count,
        "status_code": "LIVE_EDGE_GATE_BLOCKED",
        "reason": (
            f"LIVE_EDGE_GATE_BLOCKED: {summary['banner']} "
            f"Submit typed override '{LIVE_EDGE_OVERRIDE_PHRASE}' or trade PAPER/DEMO first."
        ),
        "edge_summary": summary,
    }


MAX_LIVE_EDGE_OVERRIDE_HOURS = 24
_FORBIDDEN_OVERRIDE_ACTORS = {"", "auto", "automated", "system", "bot", "scheduler", "factory", "cron"}


def record_live_edge_gate_override(
    db: Session,
    *,
    confirmation_text: str,
    reason: str,
    approved_by: str = "OPERATOR",
    duration_hours: int = 24,
    now_dt: Optional[datetime] = None,
    require_explicit_approver: bool = False,
) -> Tuple[bool, str, Optional[datetime]]:
    """Require exact typed confirmation phrase, approved_by & reason to temporarily override live_edge_gate.

    Hard controls (Phase 6 pre-check):
      - Automatically expires after at most 24 hours (`duration_hours` clamped to [1, 24]).
      - Requires non-empty `reason` and human `approved_by`.
      - Logs to `SystemHealthEvent` and sends a Telegram alert when set.
    """
    if str(confirmation_text or "").strip().upper() != LIVE_EDGE_OVERRIDE_PHRASE:
        return False, f"Invalid confirmation phrase. Type exactly: {LIVE_EDGE_OVERRIDE_PHRASE}", None

    clean_reason = str(reason or "").strip()
    if not clean_reason:
        return False, "A non-empty override reason is required.", None

    actor = str(approved_by or "").strip()
    if actor.lower() in _FORBIDDEN_OVERRIDE_ACTORS or (require_explicit_approver and actor.upper() == "OPERATOR"):
        return False, f"A valid human operator identifier is required in approved_by (got '{actor}').", None

    st = db.query(AppSettings).filter_by(id=1).first()
    if not st:
        return False, "AppSettings not initialized.", None

    now = now_dt or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    capped_hours = max(1, min(MAX_LIVE_EDGE_OVERRIDE_HOURS, int(duration_hours)))
    until = now + timedelta(hours=capped_hours)
    st.live_edge_gate_override_until_utc = until
    st.live_edge_gate_override_reason = clean_reason[:500]
    st.live_edge_gate_override_approved_by = actor[:64]

    from backend.app.db.models import SystemHealthEvent

    db.add(
        SystemHealthEvent(
            component="LIVE_EDGE_GATE",
            severity="WARNING",
            title="LIVE_EDGE_GATE_OVERRIDE_SET",
            details_json=json.dumps(
                {
                    "approved_by": actor,
                    "reason": clean_reason[:500],
                    "requested_hours": int(duration_hours),
                    "applied_hours": capped_hours,
                    "set_at_utc": now.isoformat(),
                    "override_until_utc": until.isoformat(),
                }
            ),
            event_time_utc=now,
        )
    )
    db.commit()

    try:
        from backend.app.ai_brain.telegram_notifier import telegram_notifier

        telegram_notifier.dispatch_fire_and_forget(
            html_message=(
                f"⚠️ <b>LIVE EDGE GATE OVERRIDE SET</b>\n"
                f"• Approved By: <code>{actor}</code>\n"
                f"• Duration: <code>{capped_hours}h</code> (max 24h)\n"
                f"• Expires At (UTC): <code>{until.isoformat()}</code>\n"
                f"• Reason: {clean_reason[:200]}"
            ),
            category="SYSTEM",
            event_key=f"LIVE_EDGE_OVERRIDE_SET:{until.isoformat()}",
            ttl_seconds=60.0,
        )
    except Exception as exc:
        logger.debug(f"Override set Telegram alert note: {exc}")

    return True, f"Live edge gate override enabled by {actor} for {capped_hours}h until {until.isoformat()}.", until
