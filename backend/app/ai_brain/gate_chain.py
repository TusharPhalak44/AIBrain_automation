"""Single Source of Truth (SSOT) Pre-Order Gate Chain (V4 Phase 1.2).

Unifies the 3 previously duplicated gate chains:
  1. `scheduler.execute_pair_scan`
  2. `scheduler.validate_and_dispatch_plan` (M1 trigger watcher dispatch)
  3. `StrategyBacktester._evaluate_live_pipeline_gates`

Every caller constructs a `TradeCandidate` and calls `gate_chain.evaluate(candidate, ...)`.
Backtests skip live-only checks (open position lock, circuit breaker, cooldown, portfolio caps,
live equity lot sizing) via an explicit `GateCapabilities` flag object — never by duplicating gate logic.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from backend.app.core.account_state import account_state_service
from backend.app.core.clock_sync import now_utc
from backend.app.core.instruments import (
    check_session_compatibility,
    get_atr_fallback,
    get_point_size,
    get_symbol_spec,
    infer_session_tag,
    is_friday_gap_guard_active,
    is_symbol_trading_open,
)
from backend.app.core.risk_engine import risk_engine
from backend.app.core.risk_governor import clamp_adaptive_risk_multiplier, risk_governor
from backend.app.ai_brain.rule_engine import RuleHit, rule_engine
from backend.app.ai_brain.swing_structure_engine import check_htf_counter_trend_gate
from backend.app.db.models import AppSettings, TradingPairBot

logger = logging.getLogger(__name__)


@dataclass
class TradeCandidate:
    symbol: str
    mode: str
    direction: str
    entry: float
    sl: float
    tp1: float
    tp2: float
    spread_points: int
    m15_atr_14: float
    htf_consensus: str = "NEUTRAL"
    htf_bias: str = "NEUTRAL_WAIT"
    setup_archetype: str = "NONE"
    asset_class: Optional[str] = None
    digits: Optional[int] = None
    max_spread_points: Optional[int] = None
    spread_price: Optional[float] = None
    risk_pct: float = 0.50
    account_type: Optional[str] = None
    source: str = "LIVE_SCAN"
    ref_time_utc: Optional[datetime] = None
    context: Dict[str, Any] = field(default_factory=dict)


@dataclass
class GateCapabilities:
    """Explicit feature flags controlling which gates run for a caller (live vs backtest vs plan)."""

    check_weekend: bool = True
    check_session_matrix: bool = True
    check_news_blackout: bool = False
    check_open_position_lock: bool = True
    check_circuit_breaker: bool = True
    check_cooldown: bool = True
    check_portfolio_caps: bool = True
    check_risk_governor: bool = True
    check_spread_filter: bool = True
    check_zero_naked_sl: bool = True
    check_geometry_rr: bool = True
    check_lot_sizing: bool = True
    check_learned_rules: bool = True
    check_htf_consensus_non_neutral: bool = False
    check_htf_counter_trend: bool = True
    check_friday_gap: bool = True
    # Ordering flag: backtester evaluates SPREAD_FILTER + ZERO_NAKED_SL before GEOMETRY_RR;
    # live scan & plan dispatch evaluate GEOMETRY_RR -> LOT_SIZING -> SPREAD_FILTER -> ZERO_NAKED_SL.
    spread_and_naked_before_geometry: bool = False
    # Check HTF lock before learned rules (backtester) vs learned rules before HTF lock (live)
    htf_before_learned_rules: bool = False
    # Record SHADOW rule hits without blocking
    evaluate_shadow_rules: bool = False
    # Increment trigger_count on LIVE rule matches
    increment_rule_triggers: bool = True
    # Optional max age (seconds) for DB_PROFILE equity staleness check
    max_equity_age_sec: Optional[float] = None

    @classmethod
    def for_live_scan(cls) -> "GateCapabilities":
        # [FIX] The live scan now re-runs every operational guard at dispatch time (same as plan dispatch).
        # The pre-scan checks in execute_pair_scan stay as cheap early exits that save Gemini calls, but they
        # were (a) skipped entirely by manual "Scan now"/"Scan all" and (b) stale after a multi-second LLM call.
        # News blackout was also never enforced on this route even though the backtester enforces it.
        return cls(
            check_weekend=True,
            check_session_matrix=True,
            check_news_blackout=True,
            check_open_position_lock=True,
            check_circuit_breaker=True,
            check_cooldown=True,
            check_portfolio_caps=True,
            check_geometry_rr=True,
            check_lot_sizing=True,
            check_spread_filter=True,
            check_zero_naked_sl=True,
            check_learned_rules=True,
            check_htf_consensus_non_neutral=False,
            check_htf_counter_trend=True,
            check_friday_gap=True,
            spread_and_naked_before_geometry=False,
            htf_before_learned_rules=False,
            evaluate_shadow_rules=True,
        )

    @classmethod
    def for_plan_dispatch(cls) -> "GateCapabilities":
        return cls(
            check_weekend=True,
            check_session_matrix=True,
            check_news_blackout=True,  # [FIX] was False: live/backtest parity + hard news gate at dispatch
            check_open_position_lock=True,
            check_circuit_breaker=True,
            check_cooldown=True,
            check_portfolio_caps=True,
            check_geometry_rr=True,
            check_lot_sizing=True,
            check_spread_filter=True,
            check_zero_naked_sl=True,
            check_learned_rules=True,
            check_htf_consensus_non_neutral=False,
            check_htf_counter_trend=True,
            check_friday_gap=True,
            spread_and_naked_before_geometry=False,
            htf_before_learned_rules=False,
            evaluate_shadow_rules=True,
        )

    @classmethod
    def for_backtest(cls, gate_config: Optional[Dict[str, Any]] = None) -> "GateCapabilities":
        g = gate_config or {}
        return cls(
            check_weekend=False,
            check_session_matrix=bool(g.get("session_matrix", True)),
            check_news_blackout=bool(g.get("news_blackout", True)),
            check_open_position_lock=False,
            check_circuit_breaker=False,
            check_cooldown=False,
            check_portfolio_caps=False,
            check_risk_governor=False,
            check_spread_filter=bool(g.get("spread_filter", True)),
            check_zero_naked_sl=True,
            check_geometry_rr=bool(g.get("geometry_rr", True)),
            check_lot_sizing=False,
            check_learned_rules=bool(g.get("learned_rules", True)),
            check_htf_consensus_non_neutral=bool(g.get("htf_lock", True)),
            check_htf_counter_trend=bool(g.get("htf_lock", True)),
            check_friday_gap=bool(g.get("friday_gap", True)),
            spread_and_naked_before_geometry=True,
            htf_before_learned_rules=True,
            evaluate_shadow_rules=False,
            increment_rule_triggers=True,
        )


@dataclass
class GateResult:
    allowed: bool
    gate_name: str  # "OK" or first failing gate name
    status_code: str  # canonical status code for scheduler/API (e.g. "OK", "GEOMETRY_REJECTED")
    reasons: List[str] = field(default_factory=list)
    computed_lots: float = 0.0
    rule_hits: List[Dict[str, Any]] = field(default_factory=list)
    shadow_rule_hits: List[Dict[str, Any]] = field(default_factory=list)
    gates_passed: List[str] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)

    @property
    def primary_reason(self) -> Optional[str]:
        return self.reasons[0] if self.reasons else None

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "gate_name": self.gate_name,
            "status_code": self.status_code,
            "reasons": list(self.reasons),
            "computed_lots": self.computed_lots,
            "rule_hits": list(self.rule_hits),
            "shadow_rule_hits": list(self.shadow_rule_hits),
            "gates_passed": list(self.gates_passed),
            "context": dict(self.context),
        }


class GateChain:
    """Deterministic single-source-of-truth gate evaluator."""

    def evaluate(
        self,
        candidate: TradeCandidate,
        capabilities: GateCapabilities,
        db: Optional[Session] = None,
        pair: Optional[TradingPairBot] = None,
        settings_row: Optional[AppSettings] = None,
        historical_news: Optional[List[Dict[str, Any]]] = None,
        open_position_checker: Optional[Callable[[str, Session], Tuple[bool, str]]] = None,
        circuit_breaker_checker: Optional[Callable[[Session], Tuple[bool, str]]] = None,
        cooldown_checker: Optional[Callable[[str, str, Session], Tuple[bool, str]]] = None,
        portfolio_cap_checker: Optional[Callable[[str, str, float, Session], Tuple[bool, str]]] = None,
        min_atr_mult_override: Optional[float] = None,
        risk_multiplier: float = 1.0,
    ) -> GateResult:
        now = candidate.ref_time_utc or now_utc()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        symbol = candidate.symbol
        mode = (candidate.mode or "SCALP").upper()
        direction = (candidate.direction or "BUY").upper()
        spec = get_symbol_spec(symbol)
        asset_class = (
            candidate.asset_class
            or (pair.asset_class if pair and pair.asset_class else None)
            or (spec.asset_class if spec else "FOREX")
        ).upper()
        digits = int(
            candidate.digits
            if candidate.digits is not None
            else (pair.digits if pair and pair.digits else (spec.digits if spec else 2))
        )
        point_size = get_point_size(symbol, digits=digits)
        spread_pts = int(candidate.spread_points or 0)
        spread_price = (
            float(candidate.spread_price)
            if candidate.spread_price is not None
            else (spread_pts * point_size)
        )
        max_spread_pts = int(
            candidate.max_spread_points
            if candidate.max_spread_points is not None
            else (
                pair.max_spread_points
                if pair and pair.max_spread_points
                else (spec.max_spread_points if spec else 80)
            )
        )
        m15_atr = float(candidate.m15_atr_14 or 0.0)
        if m15_atr <= 0 and not capabilities.spread_and_naked_before_geometry:
            m15_atr = get_atr_fallback(symbol)

        sl_dist = abs(float(candidate.entry) - float(candidate.sl))
        ctx: Dict[str, Any] = dict(candidate.context or {})
        ctx.setdefault("session", infer_session_tag(now))
        ctx.setdefault(
            "htf_bias_conflict",
            (direction == "BUY" and str(candidate.htf_consensus).upper() in ("BEARISH", "ONLY_SELL"))
            or (direction == "SELL" and str(candidate.htf_consensus).upper() in ("BULLISH", "ONLY_BUY")),
        )
        ctx.setdefault(
            "spread_pct_of_sl",
            round((spread_price / sl_dist) * 100.0, 2) if sl_dist > 0 else 0.0,
        )
        ctx.setdefault(
            "m15_swing_distance_r",
            round(abs(float(candidate.tp1) - float(candidate.entry)) / sl_dist, 2)
            if (sl_dist > 0 and candidate.tp1 > 0)
            else 0.0,
        )
        ctx.setdefault("adr_used_pct", 0.0)
        ctx.setdefault("dealing_range_pct", 50.0)
        ctx.setdefault("minutes_to_news", 999.0)

        gates_passed: List[str] = []
        rule_hits_out: List[Dict[str, Any]] = []
        shadow_hits_out: List[Dict[str, Any]] = []
        computed_lots = 0.0

        def _fail(gate_name: str, status_code: str, msg: str) -> GateResult:
            return GateResult(
                allowed=False,
                gate_name=gate_name,
                status_code=status_code,
                reasons=[msg],
                computed_lots=computed_lots,
                rule_hits=rule_hits_out,
                shadow_rule_hits=shadow_hits_out,
                gates_passed=gates_passed,
                context=ctx,
            )

        # 1. Weekend Gate
        if capabilities.check_weekend:
            if not is_symbol_trading_open(symbol, asset_class, now):
                return _fail("WEEKEND_CLOSED", "WEEKEND_CLOSED", "Market closed for weekend.")
            gates_passed.append("WEEKEND_OPEN")

        # 2. Pair x Session Compatibility Matrix
        min_atr_mult = float(min_atr_mult_override) if min_atr_mult_override is not None else 1.2
        if capabilities.check_session_matrix:
            sess = check_session_compatibility(symbol, mode=mode, ref_time_utc=now)
            if not sess.get("allowed", True):
                return _fail("SESSION_MATRIX", "SESSION_BLOCKED", sess.get("reason", "Toxic session blocked"))
            if min_atr_mult_override is None:
                min_atr_mult = float(sess.get("min_atr_mult", 1.2))
            gates_passed.append("SESSION_MATRIX")

        # 3. Macro News Blackout Guard
        if capabilities.check_news_blackout:
            from backend.app.ai_brain.news_guard import news_guard

            if historical_news is not None:
                if historical_news:
                    news_res = news_guard.check_blackout(
                        symbol=symbol, current_time_utc=now, custom_events=historical_news
                    )
                    if news_res.minutes_to_release is not None:
                        ctx["minutes_to_news"] = news_res.minutes_to_release
                    if news_res.is_blackout:
                        return _fail("NEWS_BLACKOUT", "NEWS_BLACKOUT", news_res.blackout_reason or "Tier-1 news blackout")
            else:
                news_res = news_guard.check_blackout(symbol=symbol, current_time_utc=now)
                if news_res and news_res.minutes_to_release is not None:
                    ctx["minutes_to_news"] = news_res.minutes_to_release
                if news_res and news_res.is_blackout:
                    return _fail("NEWS_BLACKOUT", "NEWS_BLACKOUT", news_res.blackout_reason or "Tier-1 news blackout")
            gates_passed.append("NEWS_BLACKOUT")
        elif "minutes_to_news" not in (candidate.context or {}):
            # Populate minutes_to_news telemetry for learned rules when live
            try:
                from backend.app.ai_brain.news_guard import news_guard

                news_res = news_guard.check_blackout(symbol=symbol, current_time_utc=now)
                if news_res and news_res.minutes_to_release is not None:
                    ctx["minutes_to_news"] = news_res.minutes_to_release
            except Exception:
                pass

        # 4. Live Operational Guards (1-pos lock, DD breaker, cooldown, portfolio caps)
        if capabilities.check_open_position_lock and open_position_checker and db is not None:
            ok, msg = open_position_checker(symbol, db)
            if not ok:
                return _fail("1_POS_LOCK", "POSITION_ALREADY_OPEN", msg)
            gates_passed.append("1_POS_LOCK")

        if capabilities.check_circuit_breaker and circuit_breaker_checker and db is not None:
            ok, msg = circuit_breaker_checker(db)
            if not ok:
                return _fail("CIRCUIT_BREAKER", "CIRCUIT_BREAKER_ACTIVE", msg)
            gates_passed.append("CIRCUIT_BREAKER")

        if capabilities.check_cooldown and cooldown_checker and db is not None:
            ok, msg = cooldown_checker(symbol, mode, db)
            if not ok:
                return _fail("COOLDOWN", "COOLDOWN_ACTIVE", msg)
            gates_passed.append("COOLDOWN")

        if capabilities.check_portfolio_caps and portfolio_cap_checker and db is not None:
            ok, msg = portfolio_cap_checker(symbol, direction, float(candidate.risk_pct), db)
            if not ok:
                return _fail("CORRELATION_CAPS", "CAP_REJECTED", msg)
            gates_passed.append("CORRELATION_CAPS")

        # 4b. Single-Authority RiskGovernor (Daily/Weekly/Monthly DD, Margin Ceiling, Open Risk %, Consecutive Losses)
        if capabilities.check_risk_governor and db is not None:
            # Phase 7 Hardening: Ledger/Broker divergence lasting >2 reconcile passes blocks all new entries
            from backend.app.core.hardening import divergence_lock

            eff_acc = candidate.account_type
            if not eff_acc:
                st_row = db.query(AppSettings).filter_by(id=1).first()
                eff_acc = st_row.active_account_type if st_row else "DEMO"
            div_blocked, div_reason = divergence_lock.is_blocked(eff_acc)
            if div_blocked:
                return _fail("DIVERGENCE_LOCK", "DIVERGENCE_BLOCKED", div_reason)

            rg_dec = risk_governor.evaluate_pre_trade(
                db,
                symbol=symbol,
                direction=direction,
                mode=mode,
                proposed_risk_pct=float(candidate.risk_pct),
                learned_multiplier=risk_multiplier,
                account_type=candidate.account_type,
                now_dt=now,
                commit_state=False,
            )
            if not rg_dec.allowed:
                return _fail("RISK_GOVERNOR", rg_dec.code, rg_dec.reason)
            gates_passed.append("RISK_GOVERNOR")

        # Helper closures for spread, zero-naked, geometry, lot sizing
        def _run_spread() -> Optional[GateResult]:
            if not capabilities.check_spread_filter:
                return None
            sp_ok, sp_msg = risk_engine.check_spread_filter(spread_pts, max_spread_pts)
            if not sp_ok:
                return _fail("SPREAD_FILTER", "SPREAD_REJECTED", sp_msg)
            gates_passed.append("SPREAD_FILTER")
            return None

        def _run_naked() -> Optional[GateResult]:
            if not capabilities.check_zero_naked_sl:
                return None
            naked_ok, naked_msg = risk_engine.validate_zero_naked_trade(candidate.sl, candidate.entry, direction)
            if not naked_ok:
                return _fail("ZERO_NAKED_SL", "ZERO_NAKED_REJECTED", naked_msg)
            gates_passed.append("ZERO_NAKED_SL")
            return None

        def _run_geometry() -> Optional[GateResult]:
            if not capabilities.check_geometry_rr:
                return None
            geom_ok, geom_msg = risk_engine.validate_trade_geometry_and_rr(
                direction=direction,
                entry=candidate.entry,
                sl=candidate.sl,
                tp1=candidate.tp1,
                tp2=candidate.tp2,
                mode=mode,
                current_spread_price=spread_price,
                ltf_atr_14=m15_atr,
                min_atr_mult=min_atr_mult,
                symbol=symbol,
            )
            if not geom_ok:
                return _fail("GEOMETRY_RR", "GEOMETRY_REJECTED", geom_msg)
            gates_passed.append("GEOMETRY_RR")
            return None

        def _run_lot_sizing() -> Optional[GateResult]:
            nonlocal computed_lots
            if not capabilities.check_lot_sizing:
                return None
            eq_ok, equity, snap, eq_msg = account_state_service.get_sizing_equity(
                db=db,
                account_type=candidate.account_type,
                max_age_sec=capabilities.max_equity_age_sec,
                now_dt=now,
            )
            ctx["equity_source"] = snap.source
            ctx["equity_age_sec"] = snap.age_seconds
            if not eq_ok:
                return _fail("RISK_ENGINE", "RISK_REJECTED", eq_msg)

            st_cur = settings_row
            if st_cur is None and db is not None:
                st_cur = db.query(AppSettings).filter_by(id=1).first()
            max_dollar_risk = float(getattr(st_cur, "max_dollar_risk_per_trade", 50.0) or 50.0) if st_cur else 50.0
            micro_eq = float(getattr(st_cur, "micro_account_equity_threshold", 250.0) or 250.0) if st_cur else 250.0
            micro_pct = float(getattr(st_cur, "micro_account_max_risk_pct", 5.0) or 5.0) if st_cur else 5.0

            # Rule 3: Bounded adaptive risk multiplier strictly in [0.0, 1.0] (reduce-only)
            clamped_mult = clamp_adaptive_risk_multiplier(risk_multiplier)
            if clamped_mult <= 0.0:
                return _fail("RISK_ENGINE", "ADAPTIVE_RISK_PAUSED", "Adaptive risk multiplier is 0.0 (paused).")
            _htf_is_neutral = str(candidate.htf_consensus or candidate.htf_bias or "NEUTRAL").upper() in ("NEUTRAL", "NEUTRAL_WAIT")
            if mode == "SWING" and _htf_is_neutral:
                clamped_mult = clamped_mult * 0.50
                ctx["htf_neutral_half"] = True
                logger.info(f"[HTF_NEUTRAL_HALF] {symbol} SWING {direction}: applying 50% risk multiplier (eff_mult={clamped_mult:.3f})")
            eff_risk_pct = float(candidate.risk_pct) * clamped_mult
            eff_max_dollar = min(max_dollar_risk, max_dollar_risk * clamped_mult)

            contract_size = float(pair.contract_size) if pair else float(spec.contract_size)
            tick_size = float(pair.tick_size) if pair else float(spec.tick_size)
            tick_value = float(pair.tick_value) if pair else float(spec.tick_value)
            volume_min = float(pair.volume_min) if pair else float(spec.volume_min)
            volume_step = float(pair.volume_step) if pair else float(spec.volume_step)

            ok_lot, lots, lot_msg = risk_engine.calculate_lot_size(
                equity=equity,
                risk_pct=eff_risk_pct,
                entry_price=candidate.entry,
                sl_price=candidate.sl,
                contract_size=contract_size,
                tick_size=tick_size,
                tick_value=tick_value,
                volume_min=volume_min,
                volume_step=volume_step,
                max_dollar_risk=eff_max_dollar,
                micro_account_equity_threshold=micro_eq,
                micro_account_max_risk_pct=micro_pct,
            )
            if not ok_lot:
                return _fail("RISK_ENGINE", "RISK_REJECTED", lot_msg)
            computed_lots = lots
            gates_passed.append("RISK_ENGINE")
            return None

        if capabilities.spread_and_naked_before_geometry:
            for step in (_run_spread, _run_naked, _run_geometry, _run_lot_sizing):
                res = step()
                if res is not None:
                    return res
        else:
            for step in (_run_geometry, _run_lot_sizing, _run_spread, _run_naked):
                res = step()
                if res is not None:
                    return res

        def _run_htf() -> Optional[GateResult]:
            _cons_u = str(candidate.htf_consensus or "NEUTRAL").upper()
            _is_swing_neutral = (mode == "SWING" and _cons_u in ("NEUTRAL", "NEUTRAL_WAIT"))
            if capabilities.check_htf_consensus_non_neutral:
                if _cons_u == "NEUTRAL" and not _is_swing_neutral:
                    return _fail("HTF_CONSENSUS", "BLOCKED_HTF_COUNTER_TREND", "HTF H4/H2/H1 consensus is NEUTRAL")
            if capabilities.check_htf_counter_trend:
                bias_in = candidate.htf_bias if candidate.htf_bias else candidate.htf_consensus
                htf_ok, htf_msg = check_htf_counter_trend_gate(
                    symbol, direction, bias_in, setup_archetype=candidate.setup_archetype or "NONE", mode=mode
                )
                if not htf_ok:
                    return _fail("HTF_COUNTER_TREND", "BLOCKED_HTF_COUNTER_TREND", htf_msg)
                if htf_msg == "HTF_NEUTRAL_HALF" or _is_swing_neutral:
                    ctx["htf_neutral_half"] = True
                    gates_passed.append("HTF_NEUTRAL_HALF")
                    logger.info(f"[HTF_NEUTRAL_HALF] {symbol} SWING {direction} allowed on NEUTRAL HTF at 50% risk.")
                else:
                    gates_passed.append("HTF_LOCK")
            return None

        def _run_friday() -> Optional[GateResult]:
            if not capabilities.check_friday_gap:
                return None
            if is_friday_gap_guard_active(symbol, mode=mode, ref_time_utc=now, asset_class=asset_class):
                return _fail(
                    "FRIDAY_GAP_GUARD",
                    "BLOCKED_WEEKEND_GAP_GUARD",
                    f"Friday Weekend Gap Guard active: Blocked {asset_class} SWING position after 18:30 UTC.",
                )
            gates_passed.append("FRIDAY_GAP")
            return None

        def _run_rules() -> Optional[GateResult]:
            if not capabilities.check_learned_rules or db is None:
                return None
            ev = rule_engine.evaluate_live_rules(
                symbol=symbol,
                mode=mode,
                direction=direction,
                db=db,
                context=ctx,
                increment_triggers=capabilities.increment_rule_triggers,
                include_shadow=capabilities.evaluate_shadow_rules,
            )
            for h in ev.hits:
                rule_hits_out.append({"rule_code": h.rule_code, "status": h.status, "action": h.action, "reason": h.reason})
            for sh in ev.shadow_hits:
                shadow_hits_out.append({"rule_code": sh.rule_code, "status": sh.status, "action": sh.action, "reason": sh.reason})
            if ev.blocked:
                return _fail("LEARNED_RULE", "BLOCKED_BY_LEARNED_RULE", ev.reason or "Blocked by learned rule")
            gates_passed.append("LEARNED_RULES")
            return None

        if capabilities.htf_before_learned_rules:
            for step in (_run_htf, _run_friday, _run_rules):
                res = step()
                if res is not None:
                    return res
        else:
            for step in (_run_rules, _run_htf, _run_friday):
                res = step()
                if res is not None:
                    return res

        return GateResult(
            allowed=True,
            gate_name="OK",
            status_code="OK",
            reasons=[],
            computed_lots=computed_lots,
            rule_hits=rule_hits_out,
            shadow_rule_hits=shadow_hits_out,
            gates_passed=gates_passed,
            context=ctx,
        )


gate_chain = GateChain()
