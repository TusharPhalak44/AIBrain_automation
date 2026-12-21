"""Single Source of Truth (SSOT) Learned Rule Engine (V4 Phase 1.4).

Consolidates:
1. Strict whitelisted JSON rule validation (`validate_rule`) — zero arbitrary code/fields.
2. Deterministic condition & live-rule evaluation (`evaluate_condition`, `evaluate_live_rules`)
   returning structured `RuleEvaluationResult` with matched rule codes & actions.
3. Single non-circular shadow validator (`validate_candidate_rule`) over de-duplicated
   live + backtest history with chronological OOS check and minimum sample thresholds.
4. Idempotent legacy rule migration (`migrate_legacy_rules`): converts evaluable legacy
   indicator rules (`news_guard` -> `minutes_to_news`, `ema_trend` -> `htf_bias_conflict`,
   `session_attribution` -> `session`) to structured `{field, op, value}` format and marks
   non-convertible legacy rules as `CANDIDATE` with an explanatory note.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import BacktestRun, LearnedPairRule, TradeLedger

logger = logging.getLogger(__name__)

# Whitelisted structured rule fields (extended in Phase 3 with additional pre-entry features)
ALLOWED_RULE_FIELDS = frozenset({
    "session",
    "htf_bias_conflict",
    "minutes_to_news",
    "spread_pct_of_sl",
    "adr_used_pct",
    "m15_swing_distance_r",
    "dealing_range_pct",
    # Extended V4 Phase 3 whitelisted pre-entry features
    "entry_hour_utc",
    "weekday",
    "regime",
    "sl_atr_mult",
    "planned_rr",
    "atr_percentile",
    "consecutive_losses",
    "correlation_open_count",
})

LEGACY_ALLOWED_INDICATORS = frozenset({
    "news_guard",
    "liquidity_sweep",
    "market_regime",
    "ema_trend",
    "session_attribution",
})

ALLOWED_RULE_OPS = frozenset({"==", "!=", "<", "<=", ">", ">=", "in", "not_in"})

ALLOWED_RULE_ACTIONS = frozenset({
    "BLOCK",
    "REQUIRE_CONFIRMATION",
    "REDUCE_RISK",
    "TIGHTEN_SL_MIN_ATR",
    "CAP_TP",
    "REQUIRE_SWEEP_CONFIRMATION",
})

_CODE_INJECTION_TOKENS = (
    "__import__",
    "eval(",
    "exec(",
    "import ",
    "lambda ",
    "subprocess",
    "os.system",
    "open(",
)


@dataclass
class RuleHit:
    rule_id: int
    rule_code: str
    status: str
    action: str
    reason: str
    condition: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RuleEvaluationResult:
    blocked: bool
    reason: Optional[str]
    hits: List[RuleHit] = field(default_factory=list)
    shadow_hits: List[RuleHit] = field(default_factory=list)


def validate_whitelisted_rule(condition: Dict[str, Any], action: Dict[str, Any]) -> Tuple[bool, str]:
    """Strictly validate structured (single or compound `all`) or legacy JSON condition & action."""
    if not isinstance(condition, dict) or not isinstance(action, dict):
        return False, "Condition and action must be JSON objects."

    serialized = (json.dumps(condition) + " " + json.dumps(action)).lower()
    for tok in _CODE_INJECTION_TOKENS:
        if tok in serialized:
            return False, f"Forbidden code-like token '{tok}' rejected by rule whitelist."

    act_type = str(action.get("action", "")).upper()
    if act_type not in ALLOWED_RULE_ACTIONS:
        return False, f"Action '{act_type}' is not in ALLOWED_RULE_ACTIONS ({sorted(ALLOWED_RULE_ACTIONS)})."

    # Compound conjunction {"all": [cond1, cond2]} (2-feature conjunctions from Phase 3 pattern miner)
    if "all" in condition:
        sub_list = condition.get("all")
        if not isinstance(sub_list, list) or not (1 <= len(sub_list) <= 2):
            return False, "Compound 'all' condition must contain 1 or 2 whitelisted sub-conditions."
        for sub in sub_list:
            if not isinstance(sub, dict) or "field" not in sub:
                return False, "Each sub-condition in 'all' must be a structured {'field', 'op', 'value'} object."
            ok_sub, msg_sub = validate_whitelisted_rule(sub, action)
            if not ok_sub:
                return False, msg_sub
        return True, "OK"

    # Structured condition: {"field": ..., "op": ..., "value": ...}
    field_name = condition.get("field")
    if field_name is not None:
        field_s = str(field_name)
        if field_s not in ALLOWED_RULE_FIELDS:
            return False, f"Condition field '{field_s}' is not in ALLOWED_RULE_FIELDS ({sorted(ALLOWED_RULE_FIELDS)})."
        op = str(condition.get("op", ""))
        if op not in ALLOWED_RULE_OPS:
            return False, f"Operator '{op}' is not in ALLOWED_RULE_OPS ({sorted(ALLOWED_RULE_OPS)})."
        if "value" not in condition and "val" not in condition:
            return False, "Structured condition must include 'value'."
        return True, "OK"

    # Legacy indicator-based condition (kept for validation/migration of existing rows)
    ind = condition.get("indicator")
    if ind is not None:
        ind_s = str(ind)
        if ind_s not in LEGACY_ALLOWED_INDICATORS:
            return False, f"Legacy indicator '{ind_s}' is not in LEGACY_ALLOWED_INDICATORS."
        op = str(condition.get("op", "=="))
        if op not in ALLOWED_RULE_OPS:
            return False, f"Operator '{op}' is not in ALLOWED_RULE_OPS."
        return True, "OK"

    return False, "Condition must specify a whitelisted 'field' (or legacy 'indicator')."


def evaluate_condition_against_context(condition: Dict[str, Any], context: Dict[str, Any]) -> bool:
    """Deterministically evaluate a whitelisted structured condition (single or compound `all`)."""
    if not isinstance(condition, dict) or not isinstance(context, dict):
        return False

    if "all" in condition and isinstance(condition["all"], list):
        return bool(condition["all"]) and all(
            evaluate_condition_against_context(sub, context) for sub in condition["all"]
        )

    field_name = condition.get("field")
    if not field_name or field_name not in context:
        return False
    actual = context.get(field_name)
    if actual is None:
        return False
    op = str(condition.get("op", "=="))
    target = condition.get("value", condition.get("val"))

    try:
        if op == "==":
            if isinstance(target, str) and isinstance(actual, str):
                return actual.upper() == target.upper()
            return actual == target
        if op == "!=":
            if isinstance(target, str) and isinstance(actual, str):
                return actual.upper() != target.upper()
            return actual != target
        if op == "in":
            if isinstance(target, (list, tuple, set)):
                if isinstance(actual, str):
                    return actual.upper() in {str(x).upper() for x in target}
                return actual in target
            return False
        if op == "not_in":
            if isinstance(target, (list, tuple, set)):
                if isinstance(actual, str):
                    return actual.upper() not in {str(x).upper() for x in target}
                return actual not in target
            return False
        a_num = float(actual)
        t_num = float(target)
        if op == "<":
            return a_num < t_num
        if op == "<=":
            return a_num <= t_num
        if op == ">":
            return a_num > t_num
        if op == ">=":
            return a_num >= t_num
    except (TypeError, ValueError):
        return False
    return False


def convert_legacy_condition(condition: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Convert a legacy `{indicator, ...}` rule condition into structured `{field, op, value}` if possible."""
    if not isinstance(condition, dict):
        return None, "Invalid condition JSON"
    if "field" in condition or "all" in condition:
        return condition, "Already structured"

    indicator = str(condition.get("indicator", "")).strip().lower()
    fa = str(condition.get("filter_action", "")).upper()
    rule_dir: Optional[str] = None
    if fa == "BLOCK_BUY":
        rule_dir = "BUY"
    elif fa == "BLOCK_SELL":
        rule_dir = "SELL"

    if indicator == "news_guard":
        out: Dict[str, Any] = {"field": "minutes_to_news", "op": "<=", "value": 15.0}
        if rule_dir:
            out["direction"] = rule_dir
        return out, "Converted news_guard -> minutes_to_news <= 15.0"

    if indicator == "ema_trend":
        out = {"field": "htf_bias_conflict", "op": "==", "value": True}
        if rule_dir:
            out["direction"] = rule_dir
        return out, "Converted ema_trend -> htf_bias_conflict == True"

    if indicator == "session_attribution":
        sess = condition.get("session") or condition.get("val")
        if sess:
            out = {"field": "session", "op": "==", "value": str(sess).upper()}
            if rule_dir:
                out["direction"] = rule_dir
            return out, f"Converted session_attribution -> session == {str(sess).upper()}"

    return None, f"Non-convertible legacy indicator '{indicator or 'unknown'}'"


def is_enforceable(condition_json: Optional[str]) -> bool:
    """True when the live gate can evaluate this condition. The prompt lists only these rules, so Gemini and the
    gate enforce the same set (legacy sweep/regime rules used to block in the prompt but never in code)."""
    try:
        return convert_legacy_condition(json.loads(condition_json or "{}"))[0] is not None
    except (TypeError, ValueError):
        return False


class RuleEngine:
    """Unified learned-rule evaluator, shadow validator, and legacy migrator."""

    def validate_rule(self, condition: Dict[str, Any], action: Dict[str, Any]) -> Tuple[bool, str]:
        return validate_whitelisted_rule(condition, action)

    def evaluate_condition(self, condition: Dict[str, Any], context: Dict[str, Any]) -> bool:
        return evaluate_condition_against_context(condition, context)

    def evaluate_live_rules(
        self,
        symbol: str,
        mode: str,
        direction: str,
        db: Session,
        context: Optional[Dict[str, Any]] = None,
        increment_triggers: bool = True,
        include_shadow: bool = False,
    ) -> RuleEvaluationResult:
        """Deterministically evaluate LIVE/LOCKED (and optionally SHADOW) learned rules."""
        clean = symbol.rstrip("#")
        statuses = ["LIVE", "LOCKED", "SHADOW"] if include_shadow else ["LIVE", "LOCKED"]
        rules = (
            db.query(LearnedPairRule)
            .filter(
                (LearnedPairRule.symbol == symbol)
                | (LearnedPairRule.symbol == clean)
                | (LearnedPairRule.symbol == f"{clean}#"),
                LearnedPairRule.status.in_(statuses),
                (LearnedPairRule.mode == mode.upper()) | (LearnedPairRule.mode == "BOTH"),
            )
            .all()
        )

        ctx = context or {}
        hits: List[RuleHit] = []
        shadow_hits: List[RuleHit] = []
        first_block_reason: Optional[str] = None

        for r in rules:
            try:
                cond = json.loads(r.condition_json) if r.condition_json else {}
                act = json.loads(r.action_json) if r.action_json else {}
                act_type = str(act.get("action", "BLOCK")).upper()
                is_shadow = (r.status or "").upper() == "SHADOW"

                matched = False
                reason = ""

                # 1. Structured whitelisted condition (single or compound `all`)
                if "field" in cond or "all" in cond:
                    rule_dir = cond.get("direction")
                    if rule_dir and str(rule_dir).upper() != direction.upper():
                        continue
                    if evaluate_condition_against_context(cond, ctx):
                        matched = True
                        if "all" in cond:
                            parts = [f"{c.get('field')} {c.get('op')} {c.get('value', c.get('val'))}" for c in cond["all"]]
                            reason = f"Blocked by Learned Rule {r.rule_code} ({' AND '.join(parts)})"
                        else:
                            reason = (
                                f"Blocked by Learned Rule {r.rule_code} "
                                f"({cond['field']} {cond.get('op')} {cond.get('value', cond.get('val'))})"
                            )
                else:
                    # 2. Legacy indicator rules (only genuinely evaluable ones may fire; never blanket-block)
                    fa = cond.get("filter_action", "")
                    indicator = cond.get("indicator", "")
                    if fa in (f"BLOCK_{direction.upper()}", "BLOCK_ALL"):
                        if indicator == "news_guard":
                            from backend.app.ai_brain.news_guard import news_guard

                            min_news = ctx.get("minutes_to_news")
                            if min_news is not None and abs(float(min_news)) <= 15.0:
                                matched = True
                                reason = f"Blocked by Learned Rule {r.rule_code} (Tier-1 news blackout)"
                            else:
                                res = news_guard.check_blackout(symbol)
                                if res and res.is_blackout:
                                    matched = True
                                    reason = f"Blocked by Learned Rule {r.rule_code} (Tier-1 news blackout: {res.event_title})"
                        elif indicator == "ema_trend":
                            if ctx.get("htf_bias_conflict") is True:
                                matched = True
                                reason = f"Blocked by Learned Rule {r.rule_code} (counter-trend vs HTF bias)"
                        elif indicator in LEGACY_ALLOWED_INDICATORS:
                            logger.debug(
                                f"Legacy rule {r.rule_code} ({indicator}) is not evaluable live; not enforced."
                            )
                            continue
                        else:
                            matched = True
                            reason = f"Blocked by Learned Rule {r.rule_code} ({indicator or 'filter'})"

                if not matched:
                    continue

                hit = RuleHit(
                    rule_id=r.id,
                    rule_code=r.rule_code,
                    status=r.status,
                    action=act_type,
                    reason=reason,
                    condition=cond,
                )

                if is_shadow:
                    shadow_hits.append(hit)
                    continue

                hits.append(hit)
                if increment_triggers:
                    r.trigger_count = int(r.trigger_count or 0) + 1
                    db.commit()
                if act_type in ("BLOCK", "REQUIRE_CONFIRMATION") and first_block_reason is None:
                    first_block_reason = reason
                    logger.info(f"[LEARNED_RULE_TRIGGER] {r.rule_code} on {symbol} {direction}: {reason}")
                    if not include_shadow:
                        return RuleEvaluationResult(blocked=True, reason=first_block_reason, hits=hits, shadow_hits=shadow_hits)
            except Exception as e:
                logger.warning(f"Error evaluating rule {r.rule_code}: {e}")

        return RuleEvaluationResult(
            blocked=first_block_reason is not None,
            reason=first_block_reason,
            hits=hits,
            shadow_hits=shadow_hits,
        )

    def validate_candidate_rule(
        self,
        rule: LearnedPairRule,
        db: Session,
        min_supporting_losses: int = 3,
        min_winners_preserved_pct: float = 85.0,
        include_backtest_trades: bool = True,
        min_history_trades: int = 20,
    ) -> Tuple[bool, Decimal, str]:
        """
        Single non-circular shadow validator across live closed TradeLedger + de-duplicated BacktestRun trades.
        Promotes ONLY if:
          1. Whitelist valid & evaluable (structured condition or convertible legacy condition; NEVER circular!).
          2. Supporting avoided losses >= min_supporting_losses (default 3).
          3. Winners preserved >= min_winners_preserved_pct (default 85%).
          4. Net R improves (> 0) AND Profit Factor does not worsen (pf_after >= pf_before).
          5. Chronological Out-of-Sample (last 30%) net R delta >= 0.
          6. Unique trades evaluated >= min_history_trades (default 20).
        """
        from backend.app.ai_brain.forensic_learner import forensic_learner

        cond = json.loads(rule.condition_json) if rule.condition_json else {}
        act = json.loads(rule.action_json) if rule.action_json else {}

        wl_ok, wl_msg = validate_whitelisted_rule(cond, act)
        if not wl_ok:
            return False, Decimal("0.00"), f"Whitelist validation failed: {wl_msg}"

        # Normalize convertible legacy conditions for non-circular evaluation; reject non-evaluable legacy rules
        eval_cond = cond
        if "field" not in cond and "all" not in cond:
            converted, conv_msg = convert_legacy_condition(cond)
            if converted is None:
                rule.shadow_scorecard_json = json.dumps({
                    "trades_evaluated": 0,
                    "supporting_losses": 0,
                    "reason": f"Non-evaluable legacy rule cannot be shadow-validated ({conv_msg})",
                })
                return False, Decimal("0.00"), f"Candidate held: {conv_msg}; non-evaluable legacy rule cannot auto-promote."
            eval_cond = converted

        symbol = rule.symbol
        clean = symbol.rstrip("#")

        history: List[Dict[str, Any]] = []
        live_rows = (
            db.query(TradeLedger)
            .filter(
                (TradeLedger.symbol == symbol) | (TradeLedger.symbol == clean) | (TradeLedger.symbol == f"{clean}#"),
                TradeLedger.status == "CLOSED",
            )
            .order_by(TradeLedger.closed_at_utc.asc())
            .limit(200)
            .all()
        )
        for t in live_rows:
            pre_pkt, post_pkt = forensic_learner.build_autopsy_packets_from_trade_ledger(t, db)
            history.append({
                "ts": t.closed_at_utc or t.opened_at_utc or now_utc(),
                "net_pnl": post_pkt["net_pnl_usd"],
                "r_mult": post_pkt["r_multiple"],
                "direction": pre_pkt["direction"],
                "context": pre_pkt,
                "exit_reason": post_pkt["exit_reason"],
            })

        if include_backtest_trades:
            bt_runs = (
                db.query(BacktestRun)
                .filter(
                    (BacktestRun.symbol == symbol) | (BacktestRun.symbol == clean) | (BacktestRun.symbol == f"{clean}#")
                )
                .order_by(BacktestRun.created_at_utc.desc())
                .limit(10)
                .all()
            )
            seen_bt_trades: set = set()
            for run in bt_runs:
                try:
                    trs = json.loads(run.trades_json) if run.trades_json else []
                except Exception:
                    trs = []
                for tr in trs:
                    try:
                        _ek = float(tr.get("entry_price", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        _ek = 0.0
                    dedup_key = (clean, str(tr.get("entry_time")), str(tr.get("direction")), round(_ek, 5))
                    if dedup_key in seen_bt_trades:
                        continue
                    seen_bt_trades.add(dedup_key)
                    pre_pkt, post_pkt = forensic_learner.build_autopsy_packets_from_backtest_trade(tr, run.symbol)
                    try:
                        ts_val = datetime.fromisoformat(str(tr.get("exit_time", "")).replace("Z", "+00:00"))
                    except Exception:
                        ts_val = run.created_at_utc or now_utc()
                    history.append({
                        "ts": ts_val,
                        "net_pnl": post_pkt["net_pnl_usd"],
                        "r_mult": post_pkt["r_multiple"],
                        "direction": pre_pkt["direction"],
                        "context": pre_pkt,
                        "exit_reason": post_pkt["exit_reason"],
                    })

        if not history:
            rule.shadow_scorecard_json = json.dumps({
                "trades_evaluated": 0,
                "supporting_losses": 0,
                "reason": "No historical trades available for shadow validation",
            })
            return False, Decimal("0.00"), f"Insufficient supporting losses (0 < {min_supporting_losses})."

        def _norm_ts(x):
            t = x["ts"]
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

        history.sort(key=_norm_ts)

        def _eval_subset(subset: List[Dict[str, Any]]) -> Dict[str, Any]:
            init_wins = sum(1 for x in subset if x["net_pnl"] > 0)
            init_gp = sum(x["net_pnl"] for x in subset if x["net_pnl"] > 0)
            init_gl = sum(abs(x["net_pnl"]) for x in subset if x["net_pnl"] < 0)
            from backend.app.strategy_factory.metrics import cap_profit_factor
            init_pf = cap_profit_factor((init_gp / max(init_gl, 0.01)) if init_gl > 0 else (10.0 if init_gp > 0 else 1.0))
            init_r = sum(x["r_mult"] for x in subset)
            init_pnl = sum(x["net_pnl"] for x in subset)

            kept: List[Dict[str, Any]] = []
            avoided_losses_cnt = 0
            avoided_losses_usd = 0.0
            blocked_winners_cnt = 0
            rule_dir = eval_cond.get("direction")

            for x in subset:
                if rule_dir and str(rule_dir).upper() != str(x["direction"]).upper():
                    blocked = False
                else:
                    blocked = evaluate_condition_against_context(eval_cond, x["context"])

                if blocked:
                    if x["net_pnl"] < 0:
                        avoided_losses_cnt += 1
                        avoided_losses_usd += abs(x["net_pnl"])
                    else:
                        blocked_winners_cnt += 1
                else:
                    kept.append(x)

            sim_wins = sum(1 for x in kept if x["net_pnl"] > 0)
            sim_gp = sum(x["net_pnl"] for x in kept if x["net_pnl"] > 0)
            sim_gl = sum(abs(x["net_pnl"]) for x in kept if x["net_pnl"] < 0)
            sim_pf = cap_profit_factor((sim_gp / max(sim_gl, 0.01)) if sim_gl > 0 else (10.0 if sim_gp > 0 else 1.0))
            sim_r = sum(x["r_mult"] for x in kept)
            sim_pnl = sum(x["net_pnl"] for x in kept)
            win_pres = (sim_wins / init_wins * 100.0) if init_wins > 0 else 100.0

            return {
                "init_pf": round(init_pf, 2),
                "sim_pf": round(sim_pf, 2),
                "net_r_delta": round(sim_r - init_r, 2),
                "pnl_delta": round(sim_pnl - init_pnl, 2),
                "init_pnl": round(init_pnl, 2),
                "winners_preserved_pct": round(win_pres, 2),
                "supporting_losses": avoided_losses_cnt,
                "blocked_winners": blocked_winners_cnt,
                "avoided_losses_usd": round(avoided_losses_usd, 2),
                "trades_evaluated": len(subset),
                "trades_filtered": len(subset) - len(kept),
            }

        full_m = _eval_subset(history)
        oos_net_r_delta = full_m["net_r_delta"]
        if len(history) >= 6:
            split = max(1, int(len(history) * 0.70))
            oos_m = _eval_subset(history[split:])
            oos_net_r_delta = oos_m["net_r_delta"]

        rule.profit_factor_before = Decimal(str(full_m["init_pf"]))
        rule.profit_factor_after = Decimal(str(full_m["sim_pf"]))
        rule.net_r_delta = Decimal(str(full_m["net_r_delta"]))
        rule.winners_preserved_pct = Decimal(str(full_m["winners_preserved_pct"]))
        rule.avoided_losses_usd = Decimal(str(full_m["avoided_losses_usd"]))
        rule.shadow_scorecard_json = json.dumps({
            "pf_before": full_m["init_pf"],
            "pf_after": full_m["sim_pf"],
            "net_r_delta": full_m["net_r_delta"],
            "oos_net_r_delta": oos_net_r_delta,
            "winners_preserved_pct": full_m["winners_preserved_pct"],
            "supporting_losses": full_m["supporting_losses"],
            "blocked_winners": full_m["blocked_winners"],
            "avoided_losses_usd": full_m["avoided_losses_usd"],
            "trades_evaluated": full_m["trades_evaluated"],
            "trades_filtered": full_m["trades_filtered"],
        })

        if full_m["supporting_losses"] < min_supporting_losses:
            return (
                False,
                Decimal("0.00"),
                f"Candidate held: only {full_m['supporting_losses']} supporting loss(es) (< {min_supporting_losses} minimum).",
            )
        if full_m["winners_preserved_pct"] < min_winners_preserved_pct:
            return (
                False,
                Decimal("0.00"),
                f"Candidate overfitted: preserved {full_m['winners_preserved_pct']:.1f}% winners (< {min_winners_preserved_pct:.1f}%).",
            )
        if full_m["net_r_delta"] <= 0 or full_m["sim_pf"] < full_m["init_pf"]:
            return (
                False,
                Decimal("0.00"),
                f"Candidate failed expectancy/PF check (Net R delta {full_m['net_r_delta']:+.2f}R, PF {full_m['init_pf']} -> {full_m['sim_pf']}).",
            )
        if oos_net_r_delta < 0:
            return (
                False,
                Decimal("0.00"),
                f"Candidate degraded Out-of-Sample (OOS Net R delta {oos_net_r_delta:+.2f}R < 0).",
            )
        if full_m["trades_evaluated"] < int(min_history_trades):
            return (
                False,
                Decimal("0.00"),
                f"Candidate held: only {full_m['trades_evaluated']} unique trade(s) of history "
                f"(< {int(min_history_trades)} minimum) - too small a sample to auto-promote; approve manually or gather more trades.",
            )

        imp_pct = round((full_m["pnl_delta"] / max(abs(full_m["init_pnl"]), 1.0)) * 100.0, 2)
        imp_dec = Decimal(str(min(max(imp_pct, 1.0), 99.99)))
        return (
            True,
            imp_dec,
            f"Shadow validation PASSED: {full_m['supporting_losses']} losses avoided, PF {full_m['init_pf']} -> {full_m['sim_pf']}, "
            f"+{full_m['net_r_delta']}R (OOS {oos_net_r_delta:+.2f}R), {full_m['winners_preserved_pct']}% winners preserved.",
        )

    def migrate_legacy_rules(self, db: Session) -> Dict[str, Any]:
        """
        Idempotently migrate legacy `{indicator, filter_action}` LearnedPairRule rows:
        - Convertible rules (`news_guard`, `ema_trend`, `session_attribution`) -> structured `{field, op, value}`.
        - Non-convertible rules (`liquidity_sweep`, `market_regime`, etc.) -> status='CANDIDATE' (unless LOCKED/RETIRED/DEPRECATED)
          with an explanatory note in `shadow_scorecard_json`.
        """
        rules = db.query(LearnedPairRule).all()
        converted = 0
        demoted = 0
        already_structured = 0
        details: List[Dict[str, Any]] = []

        for r in rules:
            try:
                cond = json.loads(r.condition_json) if r.condition_json else {}
            except Exception:
                cond = {}

            if "field" in cond or "all" in cond:
                already_structured += 1
                continue

            new_cond, note = convert_legacy_condition(cond)
            if new_cond is not None:
                r.condition_json = json.dumps(new_cond, sort_keys=True)
                converted += 1
                details.append({"rule_code": r.rule_code, "action": "CONVERTED", "note": note})
            else:
                if r.status not in ("LOCKED", "RETIRED", "DEPRECATED", "CANDIDATE"):
                    r.status = "CANDIDATE"
                    demoted += 1
                try:
                    sc = json.loads(r.shadow_scorecard_json) if r.shadow_scorecard_json else {}
                except Exception:
                    sc = {}
                sc["migration_note"] = f"Legacy non-convertible rule kept as CANDIDATE: {note}"
                r.shadow_scorecard_json = json.dumps(sc)
                details.append({"rule_code": r.rule_code, "action": "DEMOTED_TO_CANDIDATE", "note": note})

        if converted > 0 or demoted > 0 or details:
            db.commit()

        return {
            "total_rules": len(rules),
            "already_structured": already_structured,
            "converted": converted,
            "demoted_to_candidate": demoted,
            "details": details,
        }


rule_engine = RuleEngine()
