"""Nightly Off-Peak Learning Pipeline & Reproducible Run Logger (AIBrain V4 Phase 3.9).

Orchestrates:
  3.2 Counterfactual shadow resolution for blocked setups
  3.3 Deterministic statistical pattern mining (chronological split + embargo + bootstrap CI + BH FDR)
  3.4 Hypothesis advisor (plain-language lesson + whitelisted condition)
  3.5 Rule lifecycle transitions (CANDIDATE -> SHADOW -> LIVE -> DEPRECATED + safety rails)
  3.6 Rolling scorecards + global edge summary
  3.8 Lessons memory sync

Writes a reproducible `LearningRun` audit record with data window, counts, hypotheses tested,
FDR alpha, promoted/demoted/rejected summaries, RNG seed, and code version.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
from typing import Any, Callable, Dict, List, Optional
import pandas as pd
from sqlalchemy.orm import Session

from backend.app.ai_brain.learning.counterfactual_simulator import resolve_pending_counterfactuals
from backend.app.ai_brain.learning.hypothesis_advisor import advise_on_mined_hypotheses
from backend.app.ai_brain.learning.lessons_memory import sync_lessons_from_rules
from backend.app.ai_brain.learning.lifecycle_manager import run_lifecycle_transitions
from backend.app.ai_brain.learning.pattern_miner import evaluate_condition_mask, mine_patterns
from backend.app.ai_brain.learning.scorecard_engine import (
    compute_global_edge_summary,
    compute_scorecards,
)
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, LearnedPairRule, LearningRun, TradeFeature, TradeLedger

logger = logging.getLogger(__name__)

LEARNING_CODE_VERSION = "v4.1"

# Only BLOCKED setups that PASSED every deterministic gate are comparable to tradeable setups.
# Setups rejected by operational/deterministic gates (spread, RR floor, session, position lock, circuit breaker,
# cooldown, correlation caps, ...) say nothing about setup quality and would only distort the miner.
MINABLE_BLOCK_GATES = frozenset({"LEARNED_RULE", "SCORECARD_PAUSED"})
# The nightly job may start at any time inside this window (hours) after the configured start hour.
NIGHTLY_WINDOW_HOURS = 6


def is_safe_to_run_learning(db: Session) -> bool:
    """Ensure nightly learning job does not interrupt an active open-trade management cycle."""
    open_live = (
        db.query(TradeLedger.id)
        .filter(
            TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]),
            TradeLedger.account_type != "PAPER",
        )
        .count()
    )
    return open_live == 0


def _features_to_dataframe(rows: List[TradeFeature]) -> pd.DataFrame:
    records = []
    for r in rows:
        eff_r = None
        if r.status == "TAKEN" and r.realized_r is not None:
            eff_r = float(r.realized_r)
        elif (
            r.status == "BLOCKED"
            and r.would_have_r is not None
            and (r.blocked_by_gate or "") in MINABLE_BLOCK_GATES
        ):
            eff_r = float(r.would_have_r)
        if eff_r is None:
            continue
        records.append({
            "id": r.id,
            "symbol": r.symbol,
            "mode": r.mode,
            "direction": r.direction,
            "status": r.status,
            "entry_time_utc": r.entry_time_utc,
            "session": r.session,
            "entry_hour_utc": int(r.entry_hour_utc or 0),
            "weekday": int(r.weekday or 0),
            "htf_consensus": r.htf_consensus,
            "htf_bias_conflict": bool(r.htf_bias_conflict),
            "regime": r.regime,
            "m15_atr_14": float(r.m15_atr_14 or 0.0),
            "atr_percentile": float(r.atr_percentile or 50.0),
            "spread_pct_of_sl": float(r.spread_pct_of_sl or 0.0),
            "sl_atr_mult": float(r.sl_atr_mult or 0.0),
            "m15_swing_distance_r": float(r.m15_swing_distance_r or 0.0),
            "planned_rr": float(r.planned_rr or 0.0),
            "adr_used_pct": float(r.adr_used_pct or 0.0),
            "dealing_range_pct": float(r.dealing_range_pct or 50.0),
            "minutes_to_news": int(r.minutes_to_news if r.minutes_to_news is not None else 9999),
            "consecutive_losses": int(r.consecutive_losses or 0),
            "effective_r": eff_r,
        })
    return pd.DataFrame(records)


def _winners_preserved_pct(df: pd.DataFrame, cond: Dict[str, Any]) -> Decimal:
    """Share (%) of winning setups (effective_r > 0) that the rule would NOT block, measured on the mined data."""
    try:
        wins = (pd.to_numeric(df["effective_r"], errors="coerce") > 0).to_numpy()
        total_wins = int(wins.sum())
        if total_wins == 0:
            return Decimal("100.00")
        blocked_wins = int((evaluate_condition_mask(df, cond) & wins).sum())
        return Decimal(str(round(100.0 * (1.0 - blocked_wins / total_wins), 2)))
    except Exception:
        return Decimal("0.00")


def _deterministic_rule_code(symbol: str, mode: str, condition: Dict[str, Any]) -> str:
    base_sym = symbol.rstrip("#").upper()
    canonical = json.dumps(condition, sort_keys=True)
    digest = hashlib.sha256(f"{base_sym}|{mode.upper()}|{canonical}".encode("utf-8")).hexdigest()[:10].upper()
    return f"V4_{base_sym}_{mode.upper()}_{digest}"


def run_learning_cycle(
    db: Session,
    *,
    seed: int = 42,
    bars_provider: Optional[Callable[[str, datetime, datetime], Optional[pd.DataFrame]]] = None,
    min_history: int = 100,
    min_support: int = 30,
    fdr_alpha: float = 0.10,
    min_shadow_occurrences: int = 20,
    use_gemini_advisor: bool = False,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Execute the complete, idempotent, reproducible Phase 3 learning cycle:
      3.2 Counterfactual resolution
      3.3 Deterministic pattern mining per (symbol, mode)
      3.4 Advisor lessons & whitelisted SHADOW rule creation (idempotent by rule_code)
      3.5 Rule lifecycle transitions & over-filtering/contradiction safety rails
      3.6 Scorecards & global edge summary
      3.8 Lessons memory sync
    """
    started_at = now_dt or now_utc()
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)

    run_row = LearningRun(
        started_at_utc=started_at,
        status="RUNNING",
        fdr_alpha=Decimal(str(round(float(fdr_alpha), 4))),
        seed=int(seed),
        code_version=LEARNING_CODE_VERSION,
    )
    db.add(run_row)
    db.commit()
    db.refresh(run_row)

    try:
        # 3.2 Resolve counterfactuals for blocked setups
        cf_res = resolve_pending_counterfactuals(db, bars_provider=bars_provider, now_dt=started_at)

        all_features = db.query(TradeFeature).order_by(TradeFeature.entry_time_utc.asc()).all()
        taken_count = sum(1 for r in all_features if r.status == "TAKEN")
        blocked_count = sum(1 for r in all_features if r.status == "BLOCKED")
        win_start = all_features[0].entry_time_utc if all_features else None
        win_end = all_features[-1].entry_time_utc if all_features else None

        # 3.3 + 3.4 Pattern mining per (symbol, mode)
        grouped: Dict[tuple, List[TradeFeature]] = {}
        for r in all_features:
            grouped.setdefault((r.symbol, (r.mode or "SCALP").upper()), []).append(r)

        total_hyps_tested = 0
        promoted_to_shadow: List[Dict[str, Any]] = []
        rejected_summary: List[Dict[str, Any]] = []

        for (sym, mode), group_rows in grouped.items():
            df = _features_to_dataframe(group_rows)
            if df.empty or len(df) < 20:
                continue
            mined = mine_patterns(
                df,
                outcome_col="effective_r",
                time_col="entry_time_utc",
                min_history=min_history,
                min_support=min_support,
                fdr_alpha=fdr_alpha,
                seed=seed,
            )
            total_hyps_tested += int(mined.get("hypotheses_tested", 0))

            surviving = mined.get("eligible_hypotheses") or []
            for rej in (mined.get("rejected_hypotheses") or [])[:5]:
                rejected_summary.append({
                    "symbol": sym,
                    "mode": mode,
                    "hypothesis_id": rej["hypothesis_id"],
                    "reasons": rej["rejection_reasons"],
                })

            if surviving:
                adv = advise_on_mined_hypotheses(
                    symbol=sym,
                    mode=mode,
                    surviving_hypotheses=surviving,
                    use_gemini=use_gemini_advisor,
                )
                lesson_by_hid = {l["hypothesis_id"]: l["lesson_text"] for l in adv.get("lessons", [])}

                for h in surviving:
                    cond = h["condition"]
                    rule_code = _deterministic_rule_code(sym, mode, cond)
                    existing = db.query(LearnedPairRule).filter_by(rule_code=rule_code).first()
                    if existing is None:
                        new_rule = LearnedPairRule(
                            rule_code=rule_code,
                            symbol=sym,
                            mode=mode,
                            status="SHADOW",  # Deterministically validated -> enters SHADOW first!
                            condition_json=json.dumps(cond),
                            action_json=json.dumps({"decision": "WAIT", "lesson": lesson_by_hid.get(h["hypothesis_id"], "")}),
                            net_r_delta=Decimal(str(round(float(h["lift_r"]), 2))),
                            winners_preserved_pct=_winners_preserved_pct(df, cond),
                            fdr_q_value=Decimal(str(round(float(h["fdr_q_value"]), 5))),
                            shadow_scorecard_json=json.dumps(h),
                            created_at_utc=started_at,
                        )
                        db.add(new_rule)
                        promoted_to_shadow.append({
                            "rule_code": rule_code,
                            "symbol": sym,
                            "mode": mode,
                            "condition": cond,
                            "lift_r": h["lift_r"],
                            "fdr_q_value": h["fdr_q_value"],
                        })
                    elif existing.status == "CANDIDATE":
                        existing.status = "SHADOW"
                        existing.fdr_q_value = Decimal(str(round(float(h["fdr_q_value"]), 5)))
                        existing.shadow_scorecard_json = json.dumps(h)
                        promoted_to_shadow.append({
                            "rule_code": rule_code,
                            "symbol": sym,
                            "mode": mode,
                            "condition": cond,
                            "lift_r": h["lift_r"],
                            "fdr_q_value": h["fdr_q_value"],
                        })
                db.commit()

        # 3.5 Rule lifecycle transitions & safety rails
        lc_res = run_lifecycle_transitions(
            db,
            min_shadow_occurrences=min_shadow_occurrences,
            seed=seed,
        )

        # 3.6 Scorecards & Global Edge Summary
        scorecards = compute_scorecards(db, seed=seed)
        edge_summary = compute_global_edge_summary(db, seed=seed)

        # 3.8 Sync validated lessons memory
        lessons_sync = sync_lessons_from_rules(db)

        # V5 Phase 6: Nightly combination live_performance rollup, drift detection & auto-demotion
        from backend.app.ai_brain.learning.continuous_learning import update_live_performance_and_drift

        combo_drift_summary = update_live_performance_and_drift(db, now_dt=started_at, seed=seed)

        completed_at = now_utc()
        run_row.completed_at_utc = completed_at
        run_row.status = "COMPLETED"
        run_row.data_window_start_utc = win_start
        run_row.data_window_end_utc = win_end
        run_row.total_features_count = len(all_features)
        run_row.taken_count = taken_count
        run_row.blocked_count = blocked_count
        run_row.counterfactuals_resolved = int(cf_res.get("resolved", 0))
        run_row.hypotheses_tested = total_hyps_tested
        run_row.promoted_to_shadow_json = json.dumps(promoted_to_shadow)
        run_row.promoted_to_live_json = json.dumps(lc_res.get("promoted_to_live", []))
        run_row.demoted_json = json.dumps(lc_res.get("demoted", []))
        run_row.rejected_json = json.dumps(rejected_summary[:25])
        run_row.over_filtering_alerts_json = json.dumps(lc_res.get("over_filtering_alerts", []))
        run_row.summary_json = json.dumps({
            "counterfactuals": cf_res,
            "edge_summary": edge_summary,
            "scorecards_count": len(scorecards),
            "contradictions": lc_res.get("contradictions", []),
            "lessons_sync": lessons_sync,
            "combination_drift": {
                "monitored": combo_drift_summary["combinations_monitored"],
                "drift_count": combo_drift_summary["drift_count"],
                "auto_demotions": combo_drift_summary["auto_demotions"],
            },
        })
        db.commit()
        db.refresh(run_row)

        return {
            "run_id": run_row.id,
            "status": "COMPLETED",
            "seed": seed,
            "code_version": LEARNING_CODE_VERSION,
            "total_features_count": len(all_features),
            "taken_count": taken_count,
            "blocked_count": blocked_count,
            "counterfactuals_resolved": cf_res.get("resolved", 0),
            "hypotheses_tested": total_hyps_tested,
            "fdr_alpha": fdr_alpha,
            "promoted_to_shadow": promoted_to_shadow,
            "promoted_to_live": lc_res.get("promoted_to_live", []),
            "demoted": lc_res.get("demoted", []),
            "over_filtering_alerts": lc_res.get("over_filtering_alerts", []),
            "contradictions": lc_res.get("contradictions", []),
            "edge_summary": edge_summary,
            "lessons_sync": lessons_sync,
            "combination_drift": combo_drift_summary,
        }
    except Exception as exc:
        logger.exception(f"Learning cycle #{run_row.id} failed: {exc}")
        run_row.status = "FAILED"
        run_row.completed_at_utc = now_utc()
        run_row.summary_json = json.dumps({"error": str(exc)})
        db.commit()
        raise


async def refresh_counterfactual_bars(session_factory) -> Dict[str, Any]:
    """Pull recent REAL closed bars from MT5 into the local cache so blocked setups can be resolved.

    Without this the counterfactual simulator only sees bars that a backtest/upload happened to cache, so most
    live blocked setups would never get a would_have_r. Best-effort: never raises, never blocks trading.
    """
    saved: Dict[str, int] = {}
    try:
        from backend.app.ai_brain.market_packet import market_packet_compiler
        from backend.app.strategy_lab.ohlcv_cache import save_ohlcv_cache

        with session_factory() as db:
            syms = [
                r[0]
                for r in db.query(TradeFeature.symbol)
                .filter(TradeFeature.status == "BLOCKED", TradeFeature.would_have_r.is_(None))
                .distinct()
                .limit(20)
                .all()
            ]
        for sym in syms:
            for tf, count in (("M1", 3000), ("M5", 1500)):
                df = await market_packet_compiler.fetch_timeframe_bars(sym, tf, count=count)
                if df is None or len(df) < 5:
                    continue
                closed = df.iloc[:-1]  # drop the still-forming bar
                keep = [c for c in ("time", "open", "high", "low", "close", "tick_volume", "spread") if c in closed.columns]
                save_ohlcv_cache(sym, tf, closed[keep])
                saved[f"{sym}:{tf}"] = int(len(closed))
    except Exception as exc:
        logger.warning(f"Counterfactual bar refresh skipped: {type(exc).__name__}: {exc}")
    return saved


class NightlyLearningScheduler:
    """Off-peak, non-blocking background scheduler for the nightly learning job."""

    def __init__(self, session_factory=None) -> None:
        from backend.app.db.session import SessionLocal
        self.session_factory = session_factory or SessionLocal
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._last_run_date_utc: Optional[str] = None

    async def start(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._loop())
            logger.info("Nightly Learning Engine background loop started.")

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()

    async def _loop(self) -> None:
        while self._running:
            try:
                now = now_utc()
                date_key = now.strftime("%Y-%m-%d")
                if self._last_run_date_utc != date_key:
                    with self.session_factory() as db:
                        st = db.query(AppSettings).filter_by(id=1).first()
                        target_hour = int(getattr(st, "nightly_learning_hour_utc", 2) or 2)
                        in_window = ((now.hour - target_hour) % 24) < NIGHTLY_WINDOW_HOURS
                        if in_window and is_safe_to_run_learning(db):
                            self._last_run_date_utc = date_key
                            await refresh_counterfactual_bars(self.session_factory)
                            await asyncio.to_thread(self._run_once_sync)
                        elif in_window:
                            logger.info("Nightly learning deferred: open live position(s); will retry within the window.")
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"Nightly learning loop error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(300.0)

    def _run_once_sync(self) -> None:
        with self.session_factory() as db:
            run_learning_cycle(db)


nightly_learning_scheduler = NightlyLearningScheduler()
