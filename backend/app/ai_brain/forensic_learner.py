"""Post-Trade Stop-Loss Forensic Learner & Adaptive Rule Engine.

Performs offline post-mortem diagnostics on stopped-out trades (exit_reason == "SL_HIT"),
identifies failure mechanisms (Liquidity Run, Counter-Trend Exhaustion, News Volatility Spike, Regime Mismatch),
generates structured JSON filter rules, and executes shadow replay validation
before promoting rules to LIVE in MySQL.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.core.instruments import infer_session_tag
from backend.app.ai_brain.rule_engine import (
    ALLOWED_RULE_ACTIONS,
    ALLOWED_RULE_FIELDS,
    ALLOWED_RULE_OPS,
    LEGACY_ALLOWED_INDICATORS,
    evaluate_condition_against_context,
    rule_engine,
    validate_whitelisted_rule,
)
from backend.app.db.models import (
    BacktestRun,
    LearnedPairRule,
    MacroNewsEvent,
    PairPatternMemory,
    TradeAutopsy,
    TradeLedger,
    TradePlan,
)
from backend.app.db.session import SessionLocal

logger = logging.getLogger(__name__)

# =============================================================================
# PHASE 4: 18-Category Mistake Taxonomy, Leakage Guard & Rule Whitelist
# =============================================================================

MISTAKE_TAXONOMY = (
    "SETUP_QUALITY",
    "ENTRY_TIMING_EARLY",
    "ENTRY_TIMING_LATE_CHASE",
    "AGAINST_HTF_BIAS",
    "SESSION_OR_TIME_OF_DAY",
    "NEWS_PROXIMITY",
    "SL_TOO_TIGHT_NOISE",
    "SL_PLACEMENT_WRONG",
    "TARGET_TOO_FAR",
    "LOW_RR_AFTER_SPREAD",
    "SPREAD_OR_SLIPPAGE",
    "LIQUIDITY_SWEEP_CONTINUED",
    "FALSE_BREAKOUT",
    "REGIME_MISMATCH",
    "OVEREXTENSION_ADR",
    "CORRELATION_STACKING",
    "MANAGEMENT_ERROR",
    "UNAVOIDABLE_VARIANCE",
)

PRE_ENTRY_ALLOWED_KEYS = frozenset({
    "symbol",
    "mode",
    "direction",
    "entry_price",
    "sl",
    "tp1",
    "tp2",
    "m1_trigger_candle",
    "m15_structure_at_entry",
    "htf_bias_consensus",
    "htf_bias_conflict",
    "session",
    "entry_hour_utc",
    "minutes_to_news",
    "spread_points",
    "spread_pct_of_sl",
    "spread_atr_ratio",
    "m15_swing_distance_r",
    "adr_used_pct",
    "dealing_range_pct",
    "m15_atr_14",
    "planned_rr",
    "active_plan_summary",
    "correlation_open_count",
})

POST_ENTRY_FORBIDDEN_KEYS = frozenset({
    "exit_price",
    "exit_reason",
    "net_pnl",
    "net_pnl_usd",
    "gross_pnl",
    "r_multiple",
    "mae_r",
    "mfe_r",
    "time_to_sl_minutes",
    "hold_minutes",
    "tp1_hit_after_sl",
    "closed_at_utc",
    "peak_unrealized_r",
    "peak_unrealized_usd",
    "realized_r",
    "realized_pnl_usd",
    "would_have_r",
    "would_have_exit_reason",
    "counterfactual_resolved_at_utc",
    "outcome",
    "pnl",
})

# Whitelisted rule constants, validate_whitelisted_rule, and evaluate_condition_against_context
# are imported from single source of truth `backend.app.ai_brain.rule_engine` (V4 Phase 1.4).


def assert_no_post_entry_leakage(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Phase 4.2 Strict Leakage Guard:
    Ensures ONLY pre-entry information is passed to avoidability judgment & rule generation.
    Raises ValueError('LEAKAGE_GUARD_VIOLATION: ...') if any post-entry field is present.
    """
    if not isinstance(payload, dict):
        raise ValueError("LEAKAGE_GUARD_VIOLATION: Pre-entry payload must be a dict.")

    leaked: List[str] = []

    def _scan(obj: Any, prefix: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_l = str(k).lower()
                if key_l in POST_ENTRY_FORBIDDEN_KEYS:
                    leaked.append(f"{prefix}{k}")
                elif isinstance(v, dict):
                    _scan(v, prefix=f"{prefix}{k}.")

    _scan(payload)
    if leaked:
        raise ValueError(
            f"LEAKAGE_GUARD_VIOLATION: Post-entry field(s) forbidden in avoidability/rule judgment: {sorted(leaked)}"
        )

    return {k: v for k, v in payload.items() if k in PRE_ENTRY_ALLOWED_KEYS}


def describe_trade_outcome(post_entry_packet: Dict[str, Any]) -> str:
    """Summarize post-entry outcome ONLY (never used for avoidability or rule synthesis)."""
    exit_r = post_entry_packet.get("exit_reason", "CLOSED")
    net_pnl = float(post_entry_packet.get("net_pnl_usd", post_entry_packet.get("net_pnl", 0.0)) or 0.0)
    r_mult = float(post_entry_packet.get("r_multiple", 0.0) or 0.0)
    mae_r = float(post_entry_packet.get("mae_r", 0.0) or 0.0)
    mfe_r = float(post_entry_packet.get("mfe_r", 0.0) or 0.0)
    t_sl = post_entry_packet.get("time_to_sl_minutes")
    tp1_after = bool(post_entry_packet.get("tp1_hit_after_sl", False))
    parts = [
        f"Outcome: {exit_r} (${net_pnl:+.2f}, {r_mult:+.2f}R).",
        f"Excursion: MAE {mae_r:.2f}R / MFE {mfe_r:.2f}R.",
    ]
    if t_sl is not None:
        parts.append(f"Duration: {float(t_sl):.1f}m.")
    if tp1_after:
        parts.append("Note: TP1 level was reached after stop-out (noise/placement check).")
    return " ".join(parts)


def judge_avoidability_and_propose_rule(pre_entry_packet: Dict[str, Any]) -> Dict[str, Any]:
    """
    Phase 4.2 & 4.3 Pure Pre-Entry Forensic Classifier & Whitelisted Rule Proposer.
    STRICTLY enforces leakage guard: receives ONLY pre-entry features.
    Returns mistake_category (from 18-item MISTAKE_TAXONOMY), severity, avoidable_at_entry,
    evidence_text, and optional whitelisted (proposed_condition, proposed_action).
    """
    clean_pre = assert_no_post_entry_leakage(pre_entry_packet)

    symbol = str(clean_pre.get("symbol", "UNKNOWN"))
    direction = str(clean_pre.get("direction", "BUY")).upper()
    mode = str(clean_pre.get("mode", "SCALP")).upper()
    htf_conflict = bool(clean_pre.get("htf_bias_conflict", False))
    min_news = clean_pre.get("minutes_to_news")
    spread_pct_sl = float(clean_pre.get("spread_pct_of_sl", 0.0) or 0.0)
    adr_used = float(clean_pre.get("adr_used_pct", 0.0) or 0.0)
    dealing_rng = float(clean_pre.get("dealing_range_pct", 50.0) or 50.0)
    swing_dist_r = float(clean_pre.get("m15_swing_distance_r", 1.5) or 1.5)
    session = str(clean_pre.get("session", "UNKNOWN")).upper()
    planned_rr = float(clean_pre.get("planned_rr", 1.5) or 1.5)
    entry_p = float(clean_pre.get("entry_price", 0.0) or 0.0)
    sl_p = float(clean_pre.get("sl", 0.0) or 0.0)
    m15_atr = float(clean_pre.get("m15_atr_14", 0.0) or 0.0)
    corr_cnt = int(clean_pre.get("correlation_open_count", 0) or 0)

    proposed_cond: Optional[Dict[str, Any]] = None
    proposed_act: Optional[Dict[str, Any]] = None
    category = "UNAVOIDABLE_VARIANCE"
    severity = "LOW"
    avoidable = False
    evidence = "Pre-entry structure, HTF alignment, spread, ADR, and news buffers were within normal institutional bounds."

    # 1. News Proximity (<= 20 min)
    if min_news is not None and abs(float(min_news)) <= 20.0:
        category = "NEWS_PROXIMITY"
        severity = "CRITICAL"
        avoidable = True
        evidence = f"Entry taken {abs(float(min_news)):.1f}m from Tier-1 macro news release."
        proposed_cond = {"field": "minutes_to_news", "op": "<=", "value": 20.0}
        proposed_act = {"action": "BLOCK", "reason": "Block entries within 20m of Tier-1 macro releases"}

    # 2. Against HTF Bias
    elif htf_conflict:
        category = "AGAINST_HTF_BIAS"
        severity = "HIGH"
        avoidable = True
        evidence = f"{direction} entry conflicted with HTF H4/H2/H1 consensus ({clean_pre.get('htf_bias_consensus')})."
        proposed_cond = {"field": "htf_bias_conflict", "op": "==", "value": True}
        proposed_act = {"action": "BLOCK", "reason": "Block entries opposing HTF H4/H2/H1 consensus"}

    # 3. Spread / Slippage Erosion (>= 18% of SL)
    elif spread_pct_sl >= 18.0:
        category = "SPREAD_OR_SLIPPAGE"
        severity = "HIGH"
        avoidable = True
        evidence = f"Entry spread consumed {spread_pct_sl:.1f}% of SL distance (>= 18% threshold)."
        proposed_cond = {"field": "spread_pct_of_sl", "op": ">=", "value": 18.0}
        proposed_act = {"action": "BLOCK", "reason": "Block entries when spread exceeds 18% of SL distance"}

    # 4. Overextension ADR (>= 85% ADR already consumed)
    elif adr_used >= 85.0:
        category = "OVEREXTENSION_ADR"
        severity = "HIGH"
        avoidable = True
        evidence = f"Instrument had already consumed {adr_used:.1f}% of ADR14 before entry."
        proposed_cond = {"field": "adr_used_pct", "op": ">=", "value": 85.0}
        proposed_act = {"action": "BLOCK", "reason": "Block entries when >= 85% of ADR14 is exhausted"}

    # 5. SL Too Tight vs M15 ATR (< 0.90x M15 ATR)
    elif m15_atr > 0 and entry_p > 0 and sl_p > 0 and abs(entry_p - sl_p) < (0.90 * m15_atr):
        category = "SL_TOO_TIGHT_NOISE"
        severity = "HIGH"
        avoidable = True
        ratio = abs(entry_p - sl_p) / m15_atr
        evidence = f"Stop distance ({abs(entry_p - sl_p):.4f}) was only {ratio:.2f}x M15 ATR (< 0.90x noise floor)."
        proposed_cond = {"field": "spread_pct_of_sl", "op": ">=", "value": 12.0}
        proposed_act = {"action": "TIGHTEN_SL_MIN_ATR", "min_atr_mult": 1.35, "reason": "Require >= 1.35x M15 ATR stop floor"}

    # 6. Target Too Far / Insufficient Room to Nearest M15 Swing (< 0.85R)
    elif 0 < swing_dist_r < 0.85:
        category = "LOW_RR_AFTER_SPREAD"
        severity = "MEDIUM"
        avoidable = True
        evidence = f"Nearest opposing M15 swing was only {swing_dist_r:.2f}R away before spread friction."
        proposed_cond = {"field": "m15_swing_distance_r", "op": "<", "value": 0.90}
        proposed_act = {"action": "BLOCK", "reason": "Block setups when nearest M15 swing offers < 0.90R"}

    # 7. Late Chase into Dealing Range Extreme (BUY > 82% or SELL < 18%)
    elif (direction == "BUY" and dealing_rng >= 82.0) or (direction == "SELL" and dealing_rng <= 18.0):
        category = "ENTRY_TIMING_LATE_CHASE"
        severity = "MEDIUM"
        avoidable = True
        evidence = f"{direction} chased at {dealing_rng:.1f}% of M15 dealing range extreme."
        if direction == "BUY":
            proposed_cond = {"field": "dealing_range_pct", "op": ">=", "value": 82.0}
        else:
            proposed_cond = {"field": "dealing_range_pct", "op": "<=", "value": 18.0}
        proposed_act = {"action": "BLOCK", "reason": f"Block {direction} chases at dealing-range extreme"}

    # 8. Off-Hours / Toxic Session Entry
    elif session in ("OFF_HOURS", "ASIAN_RANGE") and not any(c in symbol.upper() for c in ("BTC", "ETH", "SOL", "XRP", "JPY", "AUD")):
        category = "SESSION_OR_TIME_OF_DAY"
        severity = "MEDIUM"
        avoidable = True
        evidence = f"Non-Asian/Non-Crypto {mode} entry taken during low-liquidity {session} session."
        proposed_cond = {"field": "session", "op": "==", "value": session}
        proposed_act = {"action": "BLOCK", "reason": f"Block {symbol} {mode} entries during {session}"}

    # 9. Correlation Stacking
    elif corr_cnt >= 2:
        category = "CORRELATION_STACKING"
        severity = "MEDIUM"
        avoidable = True
        evidence = f"Entry opened while {corr_cnt} correlated positions were already active."
        proposed_cond = {"field": "adr_used_pct", "op": ">=", "value": 70.0}
        proposed_act = {"action": "REDUCE_RISK", "risk_multiplier": 0.5, "reason": "Halve risk when correlated exposure is elevated"}

    # 10. Low Planned RR (< 1.1)
    elif 0 < planned_rr < 1.1:
        category = "TARGET_TOO_FAR"
        severity = "LOW"
        avoidable = True
        evidence = f"Planned TP1 R:R ({planned_rr:.2f}R) below clean institutional threshold."
        proposed_cond = {"field": "m15_swing_distance_r", "op": "<", "value": 1.1}
        proposed_act = {"action": "CAP_TP", "reason": "Require clean >= 1.1R M15 swing room"}

    # Validate any proposed rule through strict whitelist
    if proposed_cond and proposed_act:
        wl_ok, wl_msg = validate_whitelisted_rule(proposed_cond, proposed_act)
        if not wl_ok:
            logger.warning(f"Proposed forensic rule rejected by whitelist: {wl_msg}")
            proposed_cond = None
            proposed_act = None

    assert category in MISTAKE_TAXONOMY
    return {
        "mistake_category": category,
        "severity": severity,
        "avoidable_at_entry": avoidable,
        "evidence_text": evidence,
        "proposed_condition": proposed_cond,
        "proposed_action": proposed_act,
    }


class SLForensicDiagnosis(BaseModel):
    """Structured forensic post-mortem diagnosis for a stopped-out position."""

    trade_id: int
    symbol: str
    mode: str
    direction: str
    failure_mode: str = Field(
        ...,
        description="LIQUIDITY_RUN_PREMATURE_ENTRY, COUNTER_TREND_EXHAUSTION, NEWS_VOLATILITY_SPIKE, REGIME_MISMATCH",
    )
    diagnosis_text: str
    rule_code: str
    condition_json: Dict[str, Any]
    action_json: Dict[str, Any]
    mae_usd: float = 0.0
    mfe_usd: float = 0.0
    net_pnl_usd: float = 0.0


class ForensicLearner:
    """Automated post-trade diagnostic learner and self-healing rule generator."""

    def diagnose_trade(self, trade: TradeLedger, db: Session) -> SLForensicDiagnosis:
        """Analyze a closed losing trade and classify its root failure mode."""
        symbol = trade.symbol
        mode = trade.mode.upper() if trade.mode else "SCALP"
        direction = trade.direction.upper() if trade.direction else "BUY"
        net_pnl = float(trade.net_pnl or 0.0)
        entry_price = float(trade.entry_price or 0.0)
        sl_price = float(trade.sl or 0.0)
        exit_price = float(trade.exit_price or 0.0)

        # 1. Check for News Volatility Spike (+/- 30 min of close or open)
        check_time = trade.closed_at_utc or trade.opened_at_utc or now_utc()
        window_start = check_time - timedelta(minutes=30)
        window_end = check_time + timedelta(minutes=30)

        news_events = (
            db.query(MacroNewsEvent)
            .filter(
                MacroNewsEvent.event_time_utc >= window_start,
                MacroNewsEvent.event_time_utc <= window_end,
                MacroNewsEvent.impact == "HIGH",
            )
            .all()
        )

        if news_events:
            ev = news_events[0]
            failure_mode = "NEWS_VOLATILITY_SPIKE"
            diag_text = (
                f"Trade stopped out during Tier-1 Macro News release: '{ev.title}' ({ev.currency}) "
                f"at {ev.event_time_utc.strftime('%H:%M')} UTC. Unanticipated spread blowout or high volatility impulse."
            )
            condition = {
                "indicator": "news_guard",
                "timeframe": "M15",
                "op": "==",
                "val": "BLACKOUT_ACTIVE",
                "filter_action": f"BLOCK_{direction}",
            }
            action = {
                "action": "BLOCK",
                "reason": f"Avoid entries within 30m of {ev.currency} Tier-1 news release",
            }
        else:
            # 2. Check for Liquidity Run Premature Entry (price barely wicked SL)
            sl_distance = abs(entry_price - sl_price) if entry_price > 0 and sl_price > 0 else 1.0
            overshoot = abs(exit_price - sl_price) if exit_price > 0 and sl_price > 0 else 0.0

            if sl_distance > 0 and (overshoot / sl_distance) < 0.15:
                failure_mode = "LIQUIDITY_RUN_PREMATURE_ENTRY"
                diag_text = (
                    f"Stop Loss touched by tight liquidity sweep ({overshoot:.2f} pts overshoot, "
                    f"{(overshoot/sl_distance)*100:.1f}% of SL distance). Wicks penetrated key level before market reversal."
                )
                condition = {
                    "indicator": "liquidity_sweep",
                    "timeframe": "M15",
                    "op": "==",
                    "val": "REQUIRES_SWEEP_CONFIRMATION",
                    "filter_action": f"DELAY_{direction}",
                }
                action = {
                    "action": "REQUIRE_SWEEP_CONFIRMATION",
                    "reason": "Wait for 15-min candle close back inside range after liquidity sweep before entering",
                }
            elif mode == "SCALP" and trade.opened_at_utc and trade.closed_at_utc and (trade.closed_at_utc - trade.opened_at_utc).total_seconds() > 14400:
                # 3. Scalping trade held for > 4 hours indicates Regime Mismatch
                failure_mode = "REGIME_MISMATCH"
                diag_text = (
                    f"Scalp trade held for {(trade.closed_at_utc - trade.opened_at_utc).total_seconds()/3600:.1f} hours. "
                    "Entry occurred during trend consolidation or transition without scalp follow-through."
                )
                condition = {
                    "indicator": "market_regime",
                    "timeframe": "H1",
                    "op": "==",
                    "val": "CHOP",
                    "filter_action": "BLOCK_SCALP",
                }
                action = {
                    "action": "BLOCK",
                    "reason": "Block scalp mode trades when H1 market regime is in low-volatility chop",
                }
            else:
                # 4. Counter-Trend Exhaustion
                failure_mode = "COUNTER_TREND_EXHAUSTION"
                diag_text = (
                    f"Trade executed in counter-trend impulse against higher-timeframe order flow. "
                    f"{direction} trade on {symbol} suffered steady adverse drift."
                )
                condition = {
                    "indicator": "ema_trend",
                    "timeframe": "H4",
                    "op": "==",
                    "val": "COUNTER_TREND",
                    "filter_action": f"BLOCK_{direction}",
                }
                action = {
                    "action": "BLOCK",
                    "reason": f"Do not enter {direction} when H4 EMA21 is trending against position direction",
                }

        # Deterministic unique rule code
        rule_code = f"RULE_{symbol.replace('#', '')}_{mode}_{failure_mode[:4]}_{trade.id:04d}"

        mae_val = float(trade.mae_r or 0.0) if hasattr(trade, "mae_r") else 0.0
        mfe_val = float(trade.mfe_r or 0.0) if hasattr(trade, "mfe_r") else 0.0

        return SLForensicDiagnosis(
            trade_id=trade.id,
            symbol=symbol,
            mode=mode,
            direction=direction,
            failure_mode=failure_mode,
            diagnosis_text=diag_text,
            rule_code=rule_code,
            condition_json=condition,
            action_json=action,
            mae_usd=mae_val,
            mfe_usd=mfe_val,
            net_pnl_usd=net_pnl,
        )

    @staticmethod
    def _structured_equivalent_condition(diag: "SLForensicDiagnosis") -> Optional[Dict[str, Any]]:
        """Map a legacy diagnosis to a whitelisted, evaluable structured condition (or None)."""
        if diag.failure_mode == "NEWS_VOLATILITY_SPIKE":
            return {"field": "minutes_to_news", "op": "<", "value": 30}
        if diag.failure_mode == "COUNTER_TREND_EXHAUSTION":
            return {"field": "htf_bias_conflict", "op": "==", "value": True}
        return None

    def run_sl_hit_postmortem(
        self,
        trade_id: int,
        db: Optional[Session] = None,
    ) -> Optional[LearnedPairRule]:
        """
        Execute full forensic analysis on a stopped-out trade, generate a candidate rule,
        and replay shadow validation before persisting.
        """
        def _execute(s: Session) -> Optional[LearnedPairRule]:
            trade = s.query(TradeLedger).filter_by(id=trade_id).first()
            if not trade:
                logger.warning(f"Trade #{trade_id} not found for SL forensic analysis.")
                return None

            # Hard Guard: Trigger postmortem ONLY on true SL_HIT where price reached >= 80% of SL distance
            if trade.exit_reason != "SL_HIT":
                logger.info(f"Skipping postmortem for trade #{trade_id}: exit_reason is '{trade.exit_reason}', not SL_HIT.")
                return None

            entry_p = float(trade.entry_price or 0.0)
            sl_p = float(trade.sl or 0.0)
            exit_p = float(trade.exit_price or 0.0)
            sl_distance = abs(entry_p - sl_p)
            exit_distance = abs(entry_p - exit_p)

            if sl_distance <= 0 or (exit_distance / sl_distance) < 0.80:
                logger.warning(
                    f"Skipping postmortem for trade #{trade_id}: exit distance {exit_distance:.4f} is only "
                    f"{(exit_distance / sl_distance * 100) if sl_distance > 0 else 0:.1f}% of SL distance {sl_distance:.4f} (<80%). "
                    "Rejecting poisoned non-SL trade from rule synthesis."
                )
                return None

            # Diagnose failure mode
            diag = self.diagnose_trade(trade, s)

            # Update TradeLedger post-mortem text
            trade.loss_postmortem_text = f"[{diag.failure_mode}] {diag.diagnosis_text}"
            s.commit()

            # Check if rule with same code or identical condition already exists
            existing_rule = s.query(LearnedPairRule).filter_by(rule_code=diag.rule_code).first()
            if not existing_rule:
                # Prefer an EVALUABLE whitelisted condition over a legacy indicator tag whenever one exists,
                # so the rule can actually be shadow-validated and enforced against real context.
                cond_obj = self._structured_equivalent_condition(diag) or diag.condition_json
                cond_str = json.dumps(cond_obj, sort_keys=True)
                action_str = json.dumps(diag.action_json, sort_keys=True)
                loss_ids_str = json.dumps([diag.trade_id])

                # A single stop-out is an anecdote, not evidence: new rules ALWAYS start as CANDIDATE.
                new_rule = LearnedPairRule(
                    rule_code=diag.rule_code,
                    symbol=diag.symbol,
                    mode=diag.mode,
                    status="CANDIDATE",
                    condition_json=cond_str,
                    action_json=action_str,
                    origin_loss_ids_json=loss_ids_str,
                    backtest_net_improvement_pct=Decimal("0.00"),
                    created_at_utc=now_utc(),
                )
                s.add(new_rule)
                s.commit()
                s.refresh(new_rule)
                rule_to_validate = new_rule
            else:
                rule_to_validate = existing_rule

            prior_status = rule_to_validate.status
            if prior_status in ("LOCKED", "RETIRED", "DEPRECATED", "LIVE"):
                # Never change the status of a rule a human (or a previous validation) already decided.
                _, improvement_pct, reason = self.replay_shadow_validation(rule_to_validate, s)
                promoted = prior_status == "LIVE"
            else:
                cond_now = json.loads(rule_to_validate.condition_json) if rule_to_validate.condition_json else {}
                if "field" in cond_now:
                    promoted, improvement_pct, reason = self.validate_candidate_rule_shadow(rule_to_validate, s)
                    rule_to_validate.status = "LIVE" if promoted else "CANDIDATE"
                else:
                    # Legacy indicator rules (sweep/regime) cannot be evaluated against live context:
                    # keep as diagnostic CANDIDATE instead of enforcing something unmeasurable.
                    promoted, improvement_pct, reason = (
                        False,
                        Decimal("0.00"),
                        "Legacy non-evaluable rule kept as CANDIDATE (diagnostic only; approve manually if desired).",
                    )
                    rule_to_validate.status = "CANDIDATE"
            rule_to_validate.backtest_net_improvement_pct = improvement_pct
            s.commit()
            logger.info(
                f"Rule {rule_to_validate.rule_code} -> {rule_to_validate.status}: {reason} (+{improvement_pct}%)"
            )
            if promoted and prior_status != "LIVE":
                try:
                    import asyncio
                    from backend.app.ai_brain.telegram_notifier import telegram_notifier
                    loop = asyncio.get_running_loop()
                    loop.create_task(
                        telegram_notifier.notify_system_guardrail(
                            alert_type="RULE_PROMOTED",
                            title=f"Rule {rule_to_validate.rule_code} Active LIVE",
                            details=f"Passed shadow validation: {reason}. Net improvement: +{improvement_pct}%.",
                            action_taken="Rule activated in live execution gates after validation",
                            severity="INFO",
                        )
                    )
                except Exception as te:
                    logger.debug(f"Rule activation Telegram notification note: {te}")

            return rule_to_validate

        if db is not None:
            return _execute(db)
        with SessionLocal() as session:
            return _execute(session)

    def replay_shadow_validation(
        self,
        rule: LearnedPairRule,
        db: Session,
        min_supporting_losses: int = 3,
        min_winners_preserved_pct: float = 85.0,
        include_backtest_trades: bool = True,
        min_history_trades: int = 20,
    ) -> Tuple[bool, Decimal, str]:
        """Thin wrapper delegating to single non-circular RuleEngine shadow validator (V4 Phase 1.4)."""
        return rule_engine.validate_candidate_rule(
            rule=rule,
            db=db,
            min_supporting_losses=min_supporting_losses,
            min_winners_preserved_pct=min_winners_preserved_pct,
            include_backtest_trades=include_backtest_trades,
            min_history_trades=min_history_trades,
        )

    def evaluate_rule_pruning(self, rule_id: int, db: Session) -> bool:
        """
        Check if a LIVE rule has degraded or caused false-positive blocks and auto-transition to DEPRECATED.
        User-LOCKED rules are exempt.
        """
        rule = db.query(LearnedPairRule).filter_by(id=rule_id).first()
        if not rule or rule.status != "LIVE":
            return False

        # User-LOCKED rules are permanently exempt from automatic deprecation
        if rule.status == "LOCKED":
            return False

        # In live operation, if rolling 30-trigger performance or profit factor contribution drops below 1.0
        # or backtest_net_improvement_pct drops below zero
        if (rule.trigger_count >= 5 and float(rule.recent_profit_factor or 0.0) > 0 and float(rule.recent_profit_factor) < 1.0) or rule.backtest_net_improvement_pct < Decimal("0.0"):
            rule.status = "DEPRECATED"
            db.commit()
            logger.info(f"Rule {rule.rule_code} auto-pruned and transitioned to DEPRECATED.")
            return True

        return False

    def check_live_rules_filter(
        self,
        symbol: str,
        mode: str,
        direction: str,
        db: Session,
        context: Optional[Dict[str, Any]] = None,
        increment_triggers: bool = True,
    ) -> Tuple[bool, Optional[str]]:
        """Delegate live/locked learned-rule evaluation to unified RuleEngine SSOT."""
        ev = rule_engine.evaluate_live_rules(
            symbol=symbol,
            mode=mode,
            direction=direction,
            db=db,
            context=context,
            increment_triggers=increment_triggers,
            include_shadow=False,
        )
        return ev.blocked, ev.reason

    # =========================================================================
    # PHASE 4: Full Trade Autopsy, Backtest Loss Forensics & Strengthened Shadow
    # =========================================================================

    def build_autopsy_packets_from_trade_ledger(
        self,
        trade: TradeLedger,
        db: Session,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Build strictly separated (pre_entry_packet, post_entry_packet) from a live TradeLedger row."""
        entry_p = float(trade.entry_price or 0.0)
        sl_p = float(trade.initial_sl or trade.sl or 0.0)
        tp1_p = float(trade.tp1 or 0.0)
        tp2_p = float(trade.tp2 or 0.0)
        exit_p = float(trade.exit_price or 0.0)
        sl_dist = abs(entry_p - sl_p)
        planned_rr = round(abs(tp1_p - entry_p) / sl_dist, 2) if (sl_dist > 0 and tp1_p > 0) else 0.0

        opened_dt = trade.opened_at_utc or now_utc()
        if opened_dt.tzinfo is None:
            opened_dt = opened_dt.replace(tzinfo=timezone.utc)
        closed_dt = trade.closed_at_utc
        if closed_dt and closed_dt.tzinfo is None:
            closed_dt = closed_dt.replace(tzinfo=timezone.utc)

        # Nearest Tier-1 news proximity at entry time
        minutes_to_news = 999.0
        try:
            near_news = (
                db.query(MacroNewsEvent)
                .filter(
                    MacroNewsEvent.event_time_utc >= opened_dt - timedelta(hours=2),
                    MacroNewsEvent.event_time_utc <= opened_dt + timedelta(hours=2),
                    MacroNewsEvent.impact == "HIGH",
                )
                .all()
            )
            if near_news:
                diffs = []
                for ev in near_news:
                    et = ev.event_time_utc if ev.event_time_utc.tzinfo else ev.event_time_utc.replace(tzinfo=timezone.utc)
                    diffs.append(abs((et - opened_dt).total_seconds()) / 60.0)
                minutes_to_news = round(min(diffs), 1)
        except Exception:
            pass

        # Active TradePlan context if any
        plan_summary = None
        htf_cons = "UNKNOWN"
        try:
            pl = (
                db.query(TradePlan)
                .filter(TradePlan.symbol == trade.symbol, TradePlan.armed_at_utc <= opened_dt)
                .order_by(TradePlan.armed_at_utc.desc())
                .first()
            )
            if pl:
                htf_cons = pl.htf_bias_consensus
                plan_summary = f"Plan #{pl.id} ({pl.direction} {pl.setup_archetype}, zone [{float(pl.zone_low)}, {float(pl.zone_high)}])"
        except Exception:
            pass

        direction = (trade.direction or "BUY").upper()
        htf_conflict = (
            (direction == "BUY" and htf_cons == "BEARISH")
            or (direction == "SELL" and htf_cons == "BULLISH")
        )
        from backend.app.core.instruments import get_symbol_spec as _get_spec
        core_spec = _get_spec(trade.symbol)
        tick_size = core_spec.tick_size if core_spec else 0.01
        spread_pts = int(trade.entry_spread_points or 0)
        spread_pct_of_sl = round(((spread_pts * tick_size) / sl_dist) * 100.0, 2) if sl_dist > 0 else 0.0

        pre_entry = {
            "symbol": trade.symbol,
            "mode": (trade.mode or "SCALP").upper(),
            "direction": direction,
            "entry_price": entry_p,
            "sl": sl_p,
            "tp1": tp1_p,
            "tp2": tp2_p,
            "m1_trigger_candle": None,
            "m15_structure_at_entry": trade.ai_analysis_summary or "LIVE_EXECUTION",
            "htf_bias_consensus": htf_cons,
            "htf_bias_conflict": htf_conflict,
            "session": self._infer_session_tag(opened_dt),
            "entry_hour_utc": opened_dt.hour,
            "minutes_to_news": minutes_to_news,
            "spread_points": spread_pts,
            "spread_pct_of_sl": spread_pct_of_sl,
            "spread_atr_ratio": 0.0,
            "m15_swing_distance_r": planned_rr,
            "adr_used_pct": 0.0,
            "dealing_range_pct": 50.0,
            "m15_atr_14": 0.0,
            "planned_rr": planned_rr,
            "active_plan_summary": plan_summary,
            "correlation_open_count": 0,
        }

        hold_min = round((closed_dt - opened_dt).total_seconds() / 60.0, 1) if closed_dt else None
        post_entry = {
            "exit_price": exit_p,
            "exit_reason": trade.exit_reason or "CLOSED",
            "net_pnl_usd": float(trade.net_pnl or 0.0),
            "r_multiple": float(trade.r_multiple or 0.0),
            "mae_r": float(trade.mae_r or 0.0),
            "mfe_r": float(trade.mfe_r or 0.0),
            "time_to_sl_minutes": hold_min,
            "tp1_hit_after_sl": False,
        }
        return pre_entry, post_entry

    @staticmethod
    def build_autopsy_packets_from_backtest_trade(
        tr: Dict[str, Any],
        symbol: str,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Build strictly separated (pre_entry_packet, post_entry_packet) from a BacktestRun trade dict."""
        entry_p = float(tr.get("entry_price", 0.0) or 0.0)
        sl_p = float(tr.get("sl", 0.0) or 0.0)
        tp1_p = float(tr.get("tp1", 0.0) or 0.0)
        tp2_p = float(tr.get("tp2", 0.0) or 0.0)
        sl_dist = abs(entry_p - sl_p)
        planned_rr = round(abs(tp1_p - entry_p) / sl_dist, 2) if (sl_dist > 0 and tp1_p > 0) else 0.0
        direction = str(tr.get("direction", "BUY")).upper()
        htf_bias = str(tr.get("htf_bias", "NEUTRAL")).upper()
        htf_conflict = (direction == "BUY" and htf_bias == "BEARISH") or (direction == "SELL" and htf_bias == "BULLISH")

        from backend.app.core.instruments import get_symbol_spec as _get_spec
        core_spec = _get_spec(symbol)
        tick_size = core_spec.tick_size if core_spec else 0.01
        spread_pts = int(tr.get("spread_points", 0) or 0)
        spread_pct_sl = round(((spread_pts * tick_size) / sl_dist) * 100.0, 2) if sl_dist > 0 else 0.0
        m15_atr = float(tr.get("m15_atr_14", 0.0) or 0.0)
        spread_atr_ratio = round((spread_pts * tick_size) / m15_atr, 3) if m15_atr > 0 else 0.0

        entry_hr = 0
        try:
            dt_e = datetime.fromisoformat(str(tr.get("entry_time", "")).replace("Z", "+00:00"))
            entry_hr = dt_e.hour
        except Exception:
            pass

        pre_entry = {
            "symbol": symbol,
            "mode": str(tr.get("mode", "SCALP")).upper(),
            "direction": direction,
            "entry_price": entry_p,
            "sl": sl_p,
            "tp1": tp1_p,
            "tp2": tp2_p,
            "m1_trigger_candle": tr.get("m1_trigger_candle"),
            "m15_structure_at_entry": tr.get("m15_structure_at_entry") or "BACKTEST_SETUP",
            "htf_bias_consensus": htf_bias,
            "htf_bias_conflict": htf_conflict,
            "session": str(tr.get("session_tag", "UNKNOWN")).upper(),
            "entry_hour_utc": entry_hr,
            "minutes_to_news": tr.get("minutes_to_news", 999.0),
            "spread_points": spread_pts,
            "spread_pct_of_sl": spread_pct_sl,
            "spread_atr_ratio": spread_atr_ratio,
            "m15_swing_distance_r": float(tr.get("m15_swing_distance_r", planned_rr) or planned_rr),
            "adr_used_pct": float(tr.get("adr_used_pct", 0.0) or 0.0),
            "dealing_range_pct": float(tr.get("dealing_range_pct", 50.0) or 50.0),
            "m15_atr_14": m15_atr,
            "planned_rr": planned_rr,
            "active_plan_summary": f"Backtest trade #{tr.get('trade_id', 0)}",
            "correlation_open_count": int(tr.get("correlation_open_count", 0) or 0),
        }
        post_entry = {
            "exit_price": float(tr.get("exit_price", 0.0) or 0.0),
            "exit_reason": str(tr.get("exit_reason", "CLOSED")),
            "net_pnl_usd": float(tr.get("net_pnl", 0.0) or 0.0),
            "r_multiple": float(tr.get("r_multiple", 0.0) or 0.0),
            "mae_r": float(tr.get("mae_r", 0.0) or 0.0),
            "mfe_r": float(tr.get("mfe_r", 0.0) or 0.0),
            "time_to_sl_minutes": float(tr.get("hold_minutes", 0.0) or 0.0),
            "tp1_hit_after_sl": bool(tr.get("tp1_hit_after_sl", False)),
        }
        return pre_entry, post_entry

    def run_trade_autopsy(
        self,
        pre_entry_packet: Dict[str, Any],
        post_entry_packet: Dict[str, Any],
        db: Session,
        source: str = "LIVE",
        trade_ledger_id: Optional[int] = None,
        backtest_run_id: Optional[int] = None,
        backtest_trade_index: Optional[int] = None,
        auto_propose_rule: bool = True,
        min_supporting_losses: int = 3,
        min_winners_preserved_pct: float = 85.0,
    ) -> Tuple[TradeAutopsy, Optional[LearnedPairRule]]:
        """
        Execute a leak-free forensic Trade Autopsy, persist to trade_autopsies,
        and optionally create & shadow-validate a whitelisted CANDIDATE LearnedPairRule.
        """
        judgment = judge_avoidability_and_propose_rule(pre_entry_packet)
        outcome_text = describe_trade_outcome(post_entry_packet)

        sym = str(pre_entry_packet.get("symbol", "UNKNOWN"))
        mode = str(pre_entry_packet.get("mode", "SCALP")).upper()
        direction = str(pre_entry_packet.get("direction", "BUY")).upper()

        proposed_rule: Optional[LearnedPairRule] = None
        proposed_code: Optional[str] = None

        if auto_propose_rule and judgment["avoidable_at_entry"] and judgment["proposed_condition"] and judgment["proposed_action"]:
            cond = dict(judgment["proposed_condition"])
            act = dict(judgment["proposed_action"])
            wl_ok, _ = validate_whitelisted_rule(cond, act)
            if wl_ok:
                clean_sym = sym.replace("#", "")
                cat_short = judgment["mistake_category"][:10]
                fld_short = str(cond.get("field", "RULE"))[:10].upper()
                proposed_code = f"AUTO_{clean_sym}_{mode}_{cat_short}_{fld_short}"[:64]

                existing = db.query(LearnedPairRule).filter_by(rule_code=proposed_code).first()
                if existing:
                    proposed_rule = existing
                else:
                    origin_ids = [trade_ledger_id] if trade_ledger_id else []
                    proposed_rule = LearnedPairRule(
                        rule_code=proposed_code,
                        symbol=sym,
                        mode=mode,
                        status="CANDIDATE",
                        condition_json=json.dumps(cond, sort_keys=True),
                        action_json=json.dumps(act, sort_keys=True),
                        origin_loss_ids_json=json.dumps(origin_ids),
                        backtest_net_improvement_pct=Decimal("0.00"),
                        created_at_utc=now_utc(),
                    )
                    db.add(proposed_rule)
                    db.commit()
                    db.refresh(proposed_rule)

                # Run strengthened shadow validation (auto-promotes to LIVE ONLY if all checks pass)
                promoted, imp_pct, _ = self.validate_candidate_rule_shadow(
                    proposed_rule,
                    db,
                    min_supporting_losses=min_supporting_losses,
                    min_winners_preserved_pct=min_winners_preserved_pct,
                )
                if proposed_rule.status not in ("LOCKED", "DEPRECATED"):
                    proposed_rule.status = "LIVE" if promoted else "CANDIDATE"
                proposed_rule.backtest_net_improvement_pct = imp_pct
                db.commit()

        # Phase 3.10: Link TradeAutopsy to its corresponding TradeFeature row (shared dataset for miner + UI)
        linked_feature_id: Optional[int] = None
        try:
            from backend.app.db.models import TradeFeature
            from backend.app.ai_brain.learning.feature_store import record_trade_feature

            existing_tf = None
            if trade_ledger_id is not None:
                existing_tf = db.query(TradeFeature).filter_by(trade_ledger_id=trade_ledger_id).first()
            if existing_tf is None:
                clean_pre_for_tf = assert_no_post_entry_leakage(pre_entry_packet)
                existing_tf = record_trade_feature(
                    db=db,
                    symbol=sym,
                    mode=mode,
                    direction=direction,
                    source=source.upper(),
                    status="TAKEN",
                    entry_price=float(clean_pre_for_tf.get("entry_price") or 0.0),
                    sl=float(clean_pre_for_tf.get("sl") or 0.0),
                    tp1=float(clean_pre_for_tf.get("tp1") or 0.0),
                    tp2=float(clean_pre_for_tf.get("tp2") or 0.0),
                    trade_ledger_id=trade_ledger_id,
                    backtest_run_id=backtest_run_id,
                    features=clean_pre_for_tf,
                    realized_r=post_entry_packet.get("r_multiple"),
                    realized_pnl_usd=post_entry_packet.get("net_pnl_usd", post_entry_packet.get("net_pnl")),
                    exit_reason=post_entry_packet.get("exit_reason"),
                    commit=False,
                )
            linked_feature_id = existing_tf.id if existing_tf else None
        except Exception as tf_err:
            logger.debug(f"TradeAutopsy feature link note: {tf_err}")

        autopsy = TradeAutopsy(
            source=source.upper(),
            trade_ledger_id=trade_ledger_id,
            trade_feature_id=linked_feature_id,
            backtest_run_id=backtest_run_id,
            backtest_trade_index=backtest_trade_index,
            symbol=sym,
            mode=mode,
            direction=direction,
            mistake_category=judgment["mistake_category"],
            severity=judgment["severity"],
            avoidable_at_entry=bool(judgment["avoidable_at_entry"]),
            evidence_text=judgment["evidence_text"],
            outcome_summary=outcome_text,
            pre_entry_packet_json=json.dumps(assert_no_post_entry_leakage(pre_entry_packet), default=str),
            post_entry_packet_json=json.dumps(post_entry_packet, default=str),
            proposed_rule_code=proposed_code,
            created_at_utc=now_utc(),
        )
        db.add(autopsy)
        db.commit()
        db.refresh(autopsy)
        return autopsy, proposed_rule

    def analyze_backtest_losses(
        self,
        backtest_run_id: int,
        db: Session,
        min_supporting_losses: int = 3,
        min_winners_preserved_pct: float = 85.0,
    ) -> Dict[str, Any]:
        """Run forensic autopsies on all losing / BE-stopped / low-R (<0.30R) trades from a BacktestRun."""
        run = db.query(BacktestRun).filter_by(id=backtest_run_id).first()
        if not run:
            raise ValueError(f"BacktestRun #{backtest_run_id} not found.")

        trades = json.loads(run.trades_json) if run.trades_json else []
        created_autopsies: List[Dict[str, Any]] = []
        rules_touched: Dict[str, Dict[str, Any]] = {}

        for idx, tr in enumerate(trades):
            net_pnl = float(tr.get("net_pnl", 0.0) or 0.0)
            r_mult = float(tr.get("r_multiple", 0.0) or 0.0)
            exit_r = str(tr.get("exit_reason", ""))
            is_forensic_target = (net_pnl < 0) or (exit_r in ("SL_HIT", "BE_SL_HIT")) or (r_mult < 0.30)
            if not is_forensic_target:
                continue

            pre_pkt, post_pkt = self.build_autopsy_packets_from_backtest_trade(tr, run.symbol)
            autopsy, rule = self.run_trade_autopsy(
                pre_entry_packet=pre_pkt,
                post_entry_packet=post_pkt,
                db=db,
                source="BACKTEST",
                backtest_run_id=run.id,
                backtest_trade_index=idx,
                auto_propose_rule=True,
                min_supporting_losses=min_supporting_losses,
                min_winners_preserved_pct=min_winners_preserved_pct,
            )
            created_autopsies.append({
                "id": autopsy.id,
                "mistake_category": autopsy.mistake_category,
                "severity": autopsy.severity,
                "avoidable_at_entry": autopsy.avoidable_at_entry,
                "evidence_text": autopsy.evidence_text,
                "proposed_rule_code": autopsy.proposed_rule_code,
            })
            if rule:
                rules_touched[rule.rule_code] = {
                    "id": rule.id,
                    "rule_code": rule.rule_code,
                    "status": rule.status,
                    "winners_preserved_pct": float(rule.winners_preserved_pct),
                    "net_r_delta": float(rule.net_r_delta),
                }

        return {
            "backtest_run_id": run.id,
            "symbol": run.symbol,
            "total_trades_scanned": len(trades),
            "autopsies_created": len(created_autopsies),
            "autopsies": created_autopsies,
            "candidate_rules": list(rules_touched.values()),
        }

    def validate_candidate_rule_shadow(
        self,
        rule: LearnedPairRule,
        db: Session,
        min_supporting_losses: int = 3,
        min_winners_preserved_pct: float = 85.0,
        include_backtest_trades: bool = True,
        min_history_trades: int = 20,
    ) -> Tuple[bool, Decimal, str]:
        """Delegate shadow validation to single SSOT RuleEngine (V4 Phase 1.4)."""
        return rule_engine.validate_candidate_rule(
            rule=rule,
            db=db,
            min_supporting_losses=min_supporting_losses,
            min_winners_preserved_pct=min_winners_preserved_pct,
            include_backtest_trades=include_backtest_trades,
            min_history_trades=min_history_trades,
        )

    def update_pattern_memory_on_trade_close(
        self,
        trade_id: int,
        db: Optional[Session] = None,
    ) -> List[PairPatternMemory]:
        """
        Closed-loop self-learning: updates PairPatternMemory on trade close,
        categorizing pattern setups as PROVEN_EDGE or BLOCKED_TRAP.
        """
        def _update(s: Session) -> List[PairPatternMemory]:
            trade = s.query(TradeLedger).filter_by(id=trade_id).first()
            if not trade:
                return []

            symbol = trade.symbol
            # Normalize to symbol with #
            if not symbol.endswith("#") and ("GOLD" in symbol or "BTC" in symbol or "USD" in symbol):
                symbol = f"{symbol}#"

            mode = trade.mode.upper() if trade.mode else "SCALP"
            net_pnl = float(trade.net_pnl or 0.0)
            is_win = net_pnl > 0.0
            r_mult = float(trade.r_multiple or (1.5 if is_win else -1.0))

            # Extract detected patterns from trade record
            patterns: List[str] = []
            if trade.detected_patterns_json:
                try:
                    parsed = json.loads(trade.detected_patterns_json)
                    if isinstance(parsed, list):
                        for p in parsed:
                            if isinstance(p, dict) and p.get("pattern"):
                                patterns.append(str(p["pattern"]))
                            elif isinstance(p, dict) and p.get("pattern_name"):
                                patterns.append(str(p["pattern_name"]))
                            elif isinstance(p, dict) and p.get("pattern_type"):
                                patterns.append(str(p["pattern_type"]))
                            elif isinstance(p, str):
                                patterns.append(p)
                    elif isinstance(parsed, dict) and "patterns" in parsed:
                        patterns.extend([str(x) for x in parsed["patterns"]])
                except Exception:
                    pass

            if not patterns:
                # Default baseline pattern based on mode
                patterns = [f"{mode}_PRICE_ACTION_STRUCTURE"]
            else:
                patterns = list(dict.fromkeys(patterns))

            updated_rows: List[PairPatternMemory] = []
            now = now_utc()

            for pat_sig in patterns:
                # Query existing memory strictly isolated for this symbol, mode, and pattern signature
                row = (
                    s.query(PairPatternMemory)
                    .filter(
                        PairPatternMemory.symbol == symbol,
                        PairPatternMemory.mode == mode,
                        PairPatternMemory.pattern_signature == pat_sig,
                    )
                    .first()
                )

                if not row:
                    row = PairPatternMemory(
                        symbol=symbol,
                        mode=mode,
                        pattern_signature=pat_sig,
                        session_tag="ALL",
                        wins=1 if is_win else 0,
                        losses=0 if is_win else 1,
                        win_rate_pct=Decimal("100.00" if is_win else "0.00"),
                        avg_r_multiple=Decimal(str(round(r_mult, 2))),
                        net_pnl_usd=Decimal(str(round(net_pnl, 2))),
                        status="LEARNING",
                        last_ai_lesson=(
                            f"Initial closed trade registered: {'WIN' if is_win else 'LOSS'} "
                            f"(${net_pnl:.2f}, {r_mult:+.2f}R)."
                        ),
                        updated_at=now,
                    )
                    s.add(row)
                    s.flush()
                else:
                    new_wins = row.wins + (1 if is_win else 0)
                    new_losses = row.losses + (0 if is_win else 1)
                    tot = new_wins + new_losses
                    win_pct = (new_wins / tot) * 100.0 if tot > 0 else 0.0
                    cur_net = float(row.net_pnl_usd) + net_pnl

                    # Running average R-Multiple
                    cur_avg_r = float(row.avg_r_multiple)
                    updated_avg_r = ((cur_avg_r * (tot - 1)) + r_mult) / tot if tot > 0 else r_mult

                    row.wins = new_wins
                    row.losses = new_losses
                    row.win_rate_pct = Decimal(str(round(win_pct, 2)))
                    row.avg_r_multiple = Decimal(str(round(updated_avg_r, 2)))
                    row.net_pnl_usd = Decimal(str(round(cur_net, 2)))
                    row.updated_at = now

                    # Status classification
                    if tot >= 3:
                        if win_pct >= 60.0 and cur_net > 0:
                            row.status = "PROVEN_EDGE"
                            row.last_ai_lesson = (
                                f"Validated institutional edge: {win_pct:.1f}% win rate across {tot} trades "
                                f"(${cur_net:.2f} net, {updated_avg_r:+.2f}R avg)."
                            )
                        elif win_pct <= 35.0 or cur_net < 0:
                            row.status = "BLOCKED_TRAP"
                            row.last_ai_lesson = (
                                f"High-risk pattern trap: {win_pct:.1f}% win rate across {tot} trades "
                                f"(${cur_net:.2f} net). Automatically de-prioritized in AI prompt."
                            )
                        else:
                            row.status = "LEARNING"
                            row.last_ai_lesson = (
                                f"Pattern in active discovery: {win_pct:.1f}% win rate ({tot} trades)."
                            )
                    else:
                        row.status = "LEARNING"
                        row.last_ai_lesson = (
                            f"Sample size {tot}/3: {'WIN' if is_win else 'LOSS'} on latest execution."
                        )

                updated_rows.append(row)

            s.commit()
            return updated_rows

        if db is not None:
            return _update(db)
        with SessionLocal() as session:
            return _update(session)

    def clean_poisoned_rules(self, db: Optional[Session] = None) -> Dict[str, Any]:
        """
        Audit existing rows in learned_pair_rules and deprecate any rule
        synthesized from a mislabeled or early closed trade (<80% SL distance).
        """
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            rules = db.query(LearnedPairRule).filter(LearnedPairRule.status != "DEPRECATED").all()
            deprecated_count = 0
            deprecated_codes = []

            for r in rules:
                loss_ids = json.loads(r.origin_loss_ids_json) if r.origin_loss_ids_json else []
                is_poisoned = False

                for lid in loss_ids:
                    t = db.query(TradeLedger).filter_by(id=lid).first()
                    if not t:
                        is_poisoned = True
                        break
                    if t.exit_reason != "SL_HIT":
                        is_poisoned = True
                        break
                    sl_dist = abs(float(t.entry_price or 0.0) - float(t.sl or 0.0))
                    exit_dist = abs(float(t.entry_price or 0.0) - float(t.exit_price or 0.0))
                    if sl_dist <= 0 or (exit_dist / sl_dist) < 0.80:
                        is_poisoned = True
                        break

                if is_poisoned:
                    r.status = "DEPRECATED"
                    deprecated_count += 1
                    deprecated_codes.append(r.rule_code)

            db.commit()
            logger.info(f"clean_poisoned_rules: Deprecated {deprecated_count} poisoned rules from vault.")
            return {
                "status": "SUCCESS",
                "deprecated_count": deprecated_count,
                "deprecated_codes": deprecated_codes,
            }
        finally:
            if close_db:
                db.close()

    @staticmethod
    def _infer_session_tag(dt: Optional[datetime]) -> str:
        return infer_session_tag(dt)

    def compute_epoch_attribution(
        self,
        db: Optional[Session] = None,
        account_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Epoch-Scoped Post-Trade Attribution Analytics:
        Scopes closed trades to the current P&L epoch (closed_at_utc >= pnl_reset_timestamp_utc),
        grouped by (symbol, mode, session, exit_reason), and surfaces actionable rule suggestions.
        """
        from backend.app.db.epoch_utils import filter_closed_trades_by_epoch, get_pnl_reset_timestamp

        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            trades = filter_closed_trades_by_epoch(db, account_type=account_type, scope="current")
            reset_ts = get_pnl_reset_timestamp(db)

            buckets: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
            for t in trades:
                sym = t.symbol or "UNKNOWN"
                mode = (t.mode or "SCALP").upper()
                sess = self._infer_session_tag(t.opened_at_utc)
                exit_r = t.exit_reason or "UNKNOWN"
                key = (sym, mode, sess, exit_r)

                if key not in buckets:
                    buckets[key] = {
                        "symbol": sym,
                        "mode": mode,
                        "session": sess,
                        "exit_reason": exit_r,
                        "trades_count": 0,
                        "wins": 0,
                        "losses": 0,
                        "net_pnl_usd": 0.0,
                        "r_sum": 0.0,
                    }
                b = buckets[key]
                pnl = float(t.net_pnl or 0.0)
                r_val = float(t.r_multiple or 0.0)
                b["trades_count"] += 1
                if pnl > 0:
                    b["wins"] += 1
                elif pnl < 0:
                    b["losses"] += 1
                b["net_pnl_usd"] += pnl
                b["r_sum"] += r_val

            grouped = []
            suggestions = []
            for b in buckets.values():
                cnt = b["trades_count"]
                avg_r = round(b["r_sum"] / cnt, 2) if cnt > 0 else 0.0
                net_pnl = round(b["net_pnl_usd"], 2)
                win_rate = round((b["wins"] / cnt) * 100.0, 1) if cnt > 0 else 0.0
                row = {
                    "symbol": b["symbol"],
                    "mode": b["mode"],
                    "session": b["session"],
                    "exit_reason": b["exit_reason"],
                    "trades_count": cnt,
                    "wins": b["wins"],
                    "losses": b["losses"],
                    "win_rate_pct": win_rate,
                    "net_pnl_usd": net_pnl,
                    "avg_r": avg_r,
                }
                grouped.append(row)

                if b["losses"] >= 2 and net_pnl < 0:
                    suggestions.append({
                        "symbol": b["symbol"],
                        "mode": b["mode"],
                        "session": b["session"],
                        "exit_reason": b["exit_reason"],
                        "losses": b["losses"],
                        "net_pnl_usd": net_pnl,
                        "suggestion": (
                            f"Review {b['symbol']} {b['mode']} during {b['session']}: "
                            f"{b['losses']} losses ({net_pnl:.2f} USD) ending in {b['exit_reason']}. "
                            f"Consider tightening session filter or running Shadow Validation."
                        ),
                    })

            grouped.sort(key=lambda x: x["net_pnl_usd"])
            return {
                "pnl_reset_timestamp_utc": reset_ts.isoformat() if reset_ts else None,
                "total_epoch_trades": len(trades),
                "attribution_buckets": grouped,
                "actionable_suggestions": suggestions,
            }
        finally:
            if close_db:
                db.close()

    def apply_epoch_attribution_suggestions(
        self,
        db: Optional[Session] = None,
        account_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Convert negative-expectancy (symbol, mode, session) epoch attribution findings
        into CANDIDATE / LIVE rules in learned_pair_rules via the 3-point shadow validation gate.
        """
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            attr = self.compute_epoch_attribution(db=db, account_type=account_type)
            suggestions = attr.get("actionable_suggestions", [])
            created_rules: List[Dict[str, Any]] = []

            for s in suggestions:
                sym = s["symbol"]
                mode = s["mode"]
                sess = s["session"]
                exit_r = s["exit_reason"]
                clean_sym = sym.replace("#", "")
                rule_code = f"ATTR_{clean_sym}_{mode}_{sess[:6]}_{exit_r[:6]}"[:64]

                existing = db.query(LearnedPairRule).filter_by(rule_code=rule_code).first()
                if existing:
                    created_rules.append({
                        "rule_code": existing.rule_code,
                        "status": existing.status,
                        "already_existed": True,
                    })
                    continue

                condition = {
                    "field": "session",
                    "op": "==",
                    "value": sess,
                }
                action = {
                    "action": "BLOCK",
                    "reason": s["suggestion"],
                }
                new_rule = LearnedPairRule(
                    rule_code=rule_code,
                    symbol=sym,
                    mode=mode,
                    status="CANDIDATE",
                    condition_json=json.dumps(condition, sort_keys=True),
                    action_json=json.dumps(action, sort_keys=True),
                    origin_loss_ids_json="[]",
                    backtest_net_improvement_pct=Decimal("0.00"),
                    created_at_utc=now_utc(),
                )
                db.add(new_rule)
                db.commit()
                db.refresh(new_rule)

                promoted, imp_pct, val_reason = self.validate_candidate_rule_shadow(new_rule, db)
                new_rule.status = "LIVE" if promoted else "CANDIDATE"
                new_rule.backtest_net_improvement_pct = imp_pct
                db.commit()

                created_rules.append({
                    "rule_code": new_rule.rule_code,
                    "symbol": sym,
                    "mode": mode,
                    "session": sess,
                    "status": new_rule.status,
                    "improvement_pct": float(imp_pct),
                    "validation_reason": val_reason,
                    "already_existed": False,
                })

            return {
                "status": "SUCCESS",
                "suggestions_processed": len(suggestions),
                "rules": created_rules,
            }
        finally:
            if close_db:
                db.close()


forensic_learner = ForensicLearner()
