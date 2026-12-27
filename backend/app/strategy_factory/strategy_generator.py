"""AI Strategy Lab — Autonomous StrategyGenerator, Operator Rule Filter & Deduplicator.

Built strictly ON TOP of the Phase 4 Strategy Factory (`CombinationSpec`, `Strategy` protocol,
`entry_rule`/`sl_rule`/`tp_rule`/`exit_profile`) and Phase 6 Learning Loop.

Non-Negotiable Safety Invariants:
  1. Proposals are JSON-schema parameters over the existing `Strategy` protocol + trade/exit rules.
  2. Optional free-form Python is ONLY accepted after AST validation (`validate_strategy_ast`)
     plus an explicit denylist forbidding `mt5_actor`, `order_executor`, `MetaTrader5`,
     `backend.app.mt5_bridge`, `backend.app.db`, and `promotion_manager`, and executes exclusively
     inside the isolated multiprocessing `spawn` sandbox (`strategy_lab/sandbox.py`).
  3. Active operator `DONT` rules filter out matching proposals BEFORE they enter the factory
     (zero trials consumed).
  4. Near-identical specs are deduplicated before testing.
  5. NO AI path may ever create or request a `LIVE` or `LIVE_SMALL` lifecycle stage.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import re
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
from pydantic import BaseModel, Field
from sqlalchemy import desc
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.core.config import settings
from backend.app.db.models import (
    AIInventedSetup,
    AIStrategyProposal,
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
    OperatorRule,
)
from backend.app.execution.strategy_adapters import get_strategy, list_strategies, register_dynamic_strategy
from backend.app.execution.strategy_protocol import Signal, validate_strategy_params
from backend.app.strategy_factory import breakout_retest
from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES, cap_profit_factor
from backend.app.strategy_factory.research_memory import (
    build_pair_research_summary,
    is_dsl_hash_tested,
)
from backend.app.strategy_factory.search_space import CombinationSpec, compute_combo_hash
from backend.app.strategy_factory.setup_dsl import (
    DSLStrategyAdapter,
    SetupDSLSpec,
    build_dsl_catalog_prompt_text,
    compute_dsl_logic_hash,
    describe_dsl_plain_english,
    dsl_effective_sessions,
    make_dsl_family_id,
    normalize_dsl_setup,
    validate_dsl_setup_and_ast,
    verify_dsl_no_lookahead,
)
from backend.app.strategy_lab.sandbox import evaluate_strategy_cached, validate_strategy_ast

logger = logging.getLogger(__name__)

# Hard AST import/attribute denylist for AI-generated free-form Python strategies
FORBIDDEN_AI_CODE_MODULES = {
    "mt5_actor",
    "order_executor",
    "MetaTrader5",
    "mt5_bridge",
    "backend.app.mt5_bridge",
    "backend.app.db",
    "backend.app.db.session",
    "backend.app.db.models",
    "promotion_manager",
    "risk_governor",
    "scheduler",
    "subprocess",
    "socket",
    "requests",
    "httpx",
    "urllib",
    "shutil",
    "pathlib",
    "os",
    "sys",
}

FORBIDDEN_AI_CODE_IDENTIFIERS = {
    "mt5_actor",
    "order_executor",
    "mt5_connector",
    "SessionLocal",
    "promotion_manager",
    "promote_combination",
    "execute_auto_order",
    "order_send",
}

VALID_HTF_FILTERS = ("NONE", "H1", "H4", "CONSENSUS")
VALID_SESSIONS = ("ALL", "ASIA", "LONDON", "NY", "LONDON_NY_OVERLAP")
VALID_TRAIL_MODES = ("NONE", "ATR_CHANDELIER", "SWING_PIVOT", "HWM_TIERS", "PARABOLIC_STEP")
VALID_SL_MODES = ("ATR_MULT", "SWING_POINT", "M15_STRUCTURE", "M5_ATR", "M1_SWEEP", "FIXED_R_FROM_INVALIDATION")
VALID_TP_MODES = ("FIXED_R", "STRUCTURAL", "HYBRID", "STRATEGY", "SWING_TARGET", "SWING_LADDER")
VALID_TIMEFRAMES = ("M5", "M15", "M30", "H1", "H4")

CRYPTO_BASES = {"BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "BNBUSD", "ADAUSD", "DOGEUSD"}
METAL_BASES = {"GOLD", "SILVER", "XAUUSD", "XAGUSD"}
ENERGY_BASES = {"OILCASH", "BRENTCASH", "USOIL", "UKOIL"}


def infer_symbol_asset_class(symbol: str) -> str:
    """Return canonical asset class (`CRYPTO` | `COMMODITIES` | `FOREX`) for an XM symbol."""
    base = str(symbol or "").strip().upper().rstrip("#")
    if base in CRYPTO_BASES or base.endswith("BTC") or base.endswith("ETH"):
        return "CRYPTO"
    if base in METAL_BASES or base in ENERGY_BASES:
        return "COMMODITIES"
    return "FOREX"


def is_setup_compatible_with_symbol(
    symbol: str,
    setup_type: str,
    *,
    allow_cross_asset: bool = False,
) -> bool:
    """Restrict asset-specific setup types (e.g. `crypto_*`) to matching asset classes unless explicitly enabled."""
    if allow_cross_asset:
        return True
    s_low = str(setup_type or "").strip().lower()
    asset_cls = infer_symbol_asset_class(symbol)
    if s_low.startswith("crypto_") or "crypto" in s_low:
        return asset_cls == "CRYPTO"
    if s_low.startswith("fx_") or s_low.startswith("forex_"):
        return asset_cls == "FOREX"
    if s_low.startswith("metal_") or s_low.startswith("gold_"):
        return asset_cls == "COMMODITIES"
    return True


def _norm_symbol(sym: Optional[str]) -> str:
    if not sym:
        return "ALL"
    s = str(sym).strip().upper()
    if s in ("", "*", "ALL", "ANY"):
        return "ALL"
    return s.rstrip("#")


def _norm_scope(val: Optional[str]) -> str:
    if not val:
        return "ALL"
    s = str(val).strip().upper()
    return "ALL" if s in ("", "*", "ALL", "ANY") else s


def validate_ai_python_strategy(code: str) -> Tuple[bool, str]:
    """Validate optional AI-authored Python code with sandbox AST + live-execution isolation rules."""
    if not code or not code.strip():
        return False, "Empty Python strategy code."

    ok, msg, _ = validate_strategy_ast(code)
    if not ok:
        return False, f"SANDBOX_AST_BLOCKED: {msg}"

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"SYNTAX_ERROR: {exc}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = (alias.name or "").strip()
                root = mod.split(".")[0]
                if mod in FORBIDDEN_AI_CODE_MODULES or root in FORBIDDEN_AI_CODE_MODULES or any(
                    f in mod for f in ("mt5_actor", "order_executor", "mt5_bridge", "db.session", "promotion_manager")
                ):
                    return False, f"FORBIDDEN_IMPORT: '{mod}' is prohibited in AI Strategy Lab code."
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").strip()
            root = mod.split(".")[0] if mod else ""
            if mod in FORBIDDEN_AI_CODE_MODULES or root in FORBIDDEN_AI_CODE_MODULES or any(
                f in mod for f in ("mt5_actor", "order_executor", "mt5_bridge", "db.session", "promotion_manager")
            ):
                return False, f"FORBIDDEN_IMPORT: 'from {mod}' is prohibited in AI Strategy Lab code."
            for alias in node.names:
                if alias.name in FORBIDDEN_AI_CODE_IDENTIFIERS:
                    return False, f"FORBIDDEN_IMPORT: symbol '{alias.name}' is prohibited in AI Strategy Lab code."
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_AI_CODE_IDENTIFIERS:
                return False, f"FORBIDDEN_IDENTIFIER: '{node.id}' is prohibited in AI Strategy Lab code."
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_AI_CODE_IDENTIFIERS:
                return False, f"FORBIDDEN_ATTRIBUTE: '{node.attr}' is prohibited in AI Strategy Lab code."

    return True, "OK"


class SandboxedPythonStrategy:
    """Protocol-compatible Strategy wrapper executing validated custom Python strictly in sandbox."""

    def __init__(self, strategy_id: str, python_code: str, params_schema: Optional[Dict[str, Any]] = None) -> None:
        ok, msg = validate_ai_python_strategy(python_code)
        if not ok:
            raise ValueError(msg)
        self.id = strategy_id
        self.python_code = python_code
        self.params_schema: Dict[str, Dict[str, Any]] = dict(params_schema or {})

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        if not bars:
            return None
        df = next((v for v in bars.values() if v is not None and len(v) > 0), None)
        if df is None or len(df) < 10:
            return None
        res = evaluate_strategy_cached(self.python_code, df, params or {}, timeout_sec=3.0)
        if not isinstance(res, dict):
            return None
        sig = str(res.get("signal") or res.get("direction") or "").upper()
        if sig not in ("BUY", "SELL"):
            return None
        cur_close = float(df["close"].iloc[-1])
        entry = float(res.get("entry") or cur_close)
        sl = float(res.get("sl") or (entry * 0.995 if sig == "BUY" else entry * 1.005))
        return Signal(
            direction=sig,
            entry_type=str(res.get("entry_type") or "MARKET").upper(),
            entry_price=entry,
            invalidation_price=sl,
            reason=str(res.get("reason") or f"Sandboxed AI strategy {self.id}"),
            archetype="AI_SANDBOXED_PYTHON",
            mode=str(res.get("mode") or "SCALP").upper(),
            strategy_id=self.id,
        )


class ProposalSpecSchema(BaseModel):
    """Strict JSON schema for LLM-proposed strategies over the existing Strategy protocol."""

    symbol: str
    signal_tf: str = "M15"
    trigger_tf: str = "M15"
    strategy_id: str = "liquidity_sweep_fvg_v1"
    strategy_params: Dict[str, Any] = Field(default_factory=dict)
    htf_filter: str = "H1"
    session_window: str = "ALL"
    days_of_week: List[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])
    entry_rule: Dict[str, Any] = Field(
        default_factory=lambda: {"entry_type": "MARKET", "trigger_tf": "M15", "max_entry_drift_atr": 0.15, "limit_ttl_bars": 12}
    )
    sl_rule: Dict[str, Any] = Field(
        default_factory=lambda: {"sl_mode": "ATR_MULT", "atr_tf": "M15", "atr_mult": 1.5, "sl_buffer_atr": 0.20}
    )
    tp_rule: Dict[str, Any] = Field(
        default_factory=lambda: {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 70}
    )
    exit_profile: Dict[str, Any] = Field(
        default_factory=lambda: {
            "trail_mode": "HWM_TIERS",
            "be_trigger_r": 0.60,
            "be_offset_r": 0.05,
            "partial_pct_at_tp1": 70,
            "time_stop_bars": 0,
            "weekend_triple_swap_exit": True,
        }
    )
    regime_filter: Dict[str, Any] = Field(
        default_factory=lambda: {"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0}
    )
    rationale: str = "Hypothesis generated by AI Strategy Lab"
    parent_id: Optional[int] = None
    custom_python_code: Optional[str] = None


def coerce_proposal_to_combination_spec(
    raw: Dict[str, Any],
    *,
    fallback_symbol: str,
    fallback_setup: str,
    fallback_tf: str = "M15",
) -> Tuple[CombinationSpec, Optional[str], str]:
    """Validate and coerce an LLM or programmatic proposal dict into a canonical `CombinationSpec`."""
    available_ids = {s["id"] for s in list_strategies() if s["id"] != "gemini_pre_trigger_v1"}
    custom_code = raw.get("custom_python_code")
    if custom_code:
        ok, msg = validate_ai_python_strategy(str(custom_code))
        if not ok:
            raise ValueError(msg)

    strategy_id = str(raw.get("strategy_id") or raw.get("setup_type") or fallback_setup).strip()
    is_dsl_or_pack = strategy_id.startswith(("ai_dsl_", "pack_", "01_", "02_", "03_"))
    if not custom_code and not is_dsl_or_pack and strategy_id not in available_ids:
        strategy_id = fallback_setup if fallback_setup in available_ids else "liquidity_sweep_fvg_v1"

    if custom_code:
        validated_params = dict(raw.get("strategy_params") or {})
        if not strategy_id.startswith("ai_custom_"):
            code_sig = hashlib.sha256(str(custom_code).encode("utf-8")).hexdigest()[:10]
            strategy_id = f"ai_custom_{code_sig}"
    elif strategy_id in available_ids:
        strat = get_strategy(strategy_id)
        validated_params = validate_strategy_params(strat.params_schema, raw.get("strategy_params") or {})
    else:
        validated_params = dict(raw.get("strategy_params") or {})

    symbol = str(raw.get("symbol") or fallback_symbol).strip().upper()
    signal_tf = str(raw.get("signal_tf") or raw.get("timeframe") or fallback_tf).strip().upper()
    if signal_tf not in VALID_TIMEFRAMES:
        signal_tf = fallback_tf.upper()
    trigger_tf = str(raw.get("trigger_tf") or signal_tf).strip().upper()
    if trigger_tf not in VALID_TIMEFRAMES:
        trigger_tf = signal_tf

    htf = str(raw.get("htf_filter") or "H1").strip().upper()
    if htf not in VALID_HTF_FILTERS:
        htf = "H1"

    sess = str(raw.get("session_window") or "ALL").strip().upper()
    if sess not in VALID_SESSIONS and not re.match(r"^\d{2}:\d{2}-\d{2}:\d{2}$", sess):
        sess = "ALL"

    days_raw = raw.get("days_of_week") or [0, 1, 2, 3, 4]
    days = sorted({int(d) for d in days_raw if isinstance(d, (int, float)) and 0 <= int(d) <= 6}) or [0, 1, 2, 3, 4]

    entry_raw = dict(raw.get("entry_rule") or {})
    entry_rule = {
        "entry_type": str(entry_raw.get("entry_type") or "MARKET").upper()
        if str(entry_raw.get("entry_type") or "MARKET").upper() in ("MARKET", "LIMIT", "STOP")
        else "MARKET",
        "trigger_tf": trigger_tf,
        "max_entry_drift_atr": round(max(0.05, min(1.0, float(entry_raw.get("max_entry_drift_atr", 0.15)))), 3),
        "limit_ttl_bars": max(2, min(48, int(entry_raw.get("limit_ttl_bars", 12)))),
    }

    has_own_sl_tp = str(strategy_id).startswith(("ai_dsl_", "pack_", "01_", "02_", "03_"))

    sl_raw = dict(raw.get("sl_rule") or {})
    default_sl_mode = "FIXED_R_FROM_INVALIDATION" if has_own_sl_tp else "ATR_MULT"
    sl_mode = str(sl_raw.get("sl_mode") or default_sl_mode).upper()
    if sl_mode not in VALID_SL_MODES:
        sl_mode = default_sl_mode
    default_buf = 0.0 if sl_mode == "FIXED_R_FROM_INVALIDATION" else 0.20
    sl_rule = {
        "sl_mode": sl_mode,
        "atr_tf": str(sl_raw.get("atr_tf") or signal_tf).upper(),
        "atr_mult": round(max(0.8, min(3.5, float(sl_raw.get("atr_mult", 1.5)))), 3),
        "sl_buffer_atr": round(max(0.0, min(0.8, float(sl_raw.get("sl_buffer_atr", default_buf)))), 3),
    }

    tp_raw = dict(raw.get("tp_rule") or {})
    default_tp_mode = "STRATEGY" if has_own_sl_tp else "FIXED_R"
    tp_mode = str(tp_raw.get("tp_mode") or default_tp_mode).upper()
    if tp_mode not in VALID_TP_MODES:
        tp_mode = default_tp_mode
    tp1_r = round(max(1.0, min(4.0, float(tp_raw.get("tp1_r", 1.5)))), 3)
    tp2_r = round(max(tp1_r + 0.3, min(6.0, float(tp_raw.get("tp2_r", max(2.5, tp1_r + 1.0))))), 3)
    raw_partial = int(tp_raw.get("partial_pct_at_tp1", 70))
    partial_pct = min((0, 50, 70), key=lambda v: abs(v - raw_partial))
    tp_rule = {
        "tp_mode": tp_mode,
        "tp1_r": tp1_r,
        "tp2_r": tp2_r,
        "partial_pct_at_tp1": partial_pct,
    }
    # Mode-specific keys must survive coercion, or the backtest silently runs on defaults
    if tp_mode == "SWING_TARGET" and tp_raw.get("swing_target_lookback") is not None:
        tp_rule["swing_target_lookback"] = max(5, min(100, int(tp_raw["swing_target_lookback"])))
        tp_rule["swing_tf"] = signal_tf
    elif tp_mode == "SWING_LADDER":
        tp_rule["ladder_max_targets"] = max(3, min(5, int(tp_raw.get("ladder_max_targets", 4))))
        tp_rule["ladder_lookback"] = max(40, min(300, int(tp_raw.get("ladder_lookback", 150))))
        tp_rule["ladder_min_gap_r"] = round(max(0.5, min(2.0, float(tp_raw.get("ladder_min_gap_r", 0.7)))), 2)
        tp_rule["swing_tf"] = signal_tf

    ex_raw = dict(raw.get("exit_profile") or {})
    trail_mode = str(ex_raw.get("trail_mode") or "HWM_TIERS").upper()
    if trail_mode not in VALID_TRAIL_MODES:
        trail_mode = "HWM_TIERS"
    default_wknd = False if has_own_sl_tp else True
    exit_profile: Dict[str, Any] = {
        "trail_mode": trail_mode,
        "be_trigger_r": round(max(0.3, min(1.5, float(ex_raw.get("be_trigger_r", 0.60)))), 3),
        "be_offset_r": round(max(0.0, min(0.3, float(ex_raw.get("be_offset_r", 0.05)))), 3),
        "partial_pct_at_tp1": partial_pct,
        "time_stop_bars": max(0, min(200, int(ex_raw.get("time_stop_bars", 0)))),
        "weekend_triple_swap_exit": bool(ex_raw.get("weekend_triple_swap_exit", default_wknd)),
    }
    if trail_mode == "ATR_CHANDELIER":
        exit_profile["chandelier_atr_mult"] = round(
            max(1.0, min(4.0, float(ex_raw.get("chandelier_atr_mult", 2.0)))), 3
        )

    reg_raw = dict(raw.get("regime_filter") or {})
    regime_filter = {
        "regime": str(reg_raw.get("regime") or "ANY").upper(),
        "vol_pct_min": round(max(0.0, min(90.0, float(reg_raw.get("vol_pct_min", 0.0)))), 1),
        "vol_pct_max": round(max(10.0, min(100.0, float(reg_raw.get("vol_pct_max", 100.0)))), 1),
    }

    spec = CombinationSpec(
        strategy_id=strategy_id,
        strategy_params=validated_params,
        symbol=symbol,
        signal_tf=signal_tf,
        trigger_tf=trigger_tf,
        htf_filter=htf,
        session_window=sess,
        days_of_week=days,
        entry_rule=entry_rule,
        sl_rule=sl_rule,
        tp_rule=tp_rule,
        exit_profile=exit_profile,
        regime_filter=regime_filter,
    )
    rationale = str(raw.get("rationale") or f"AI Strategy Lab candidate for {symbol} {signal_tf} ({strategy_id})").strip()
    return spec, (str(custom_code) if custom_code else None), rationale


# ==============================================================================
# OPERATOR `DONT` RULE PRE-TEST FILTER (Enforced BEFORE Factory Testing!)
# ==============================================================================

def _session_conflicts_with_dont_rule(proposal_session: str, rule_session: str) -> bool:
    """Return True if a proposal's session window would trade during a forbidden `rule_session`."""
    rs = _norm_scope(rule_session)
    if rs == "ALL":
        return True
    ps = _norm_scope(proposal_session)
    # Normalize aliases
    alias = {"ASIAN": "ASIA", "NEW_YORK": "NY"}
    rs = alias.get(rs, rs)
    ps = alias.get(ps, ps)
    # If proposal trades ALL sessions, it INCLUDES the forbidden session!
    if ps == "ALL":
        return True
    if ps == rs:
        return True
    if rs == "LONDON_NY_OVERLAP" and ps in ("LONDON", "NY", "LONDON_NY_OVERLAP"):
        return True
    if ps == "LONDON_NY_OVERLAP" and rs in ("LONDON", "NY"):
        return True
    return False


def _resolve_effective_sessions(spec: CombinationSpec, effective_sessions: Optional[List[str]]) -> List[str]:
    """Sessions the candidate can actually trade.

    Explicit `effective_sessions` wins; otherwise a registered AI DSL family contributes its
    SESSION_FILTER set (`dsl_effective_sessions`); otherwise `[session_window]`.
    """
    if effective_sessions is not None:
        return [_norm_scope(s) for s in effective_sessions]
    sid = str(spec.strategy_id or "")
    if sid.startswith("ai_dsl_"):
        try:
            strat = get_strategy(sid)
            if isinstance(strat, DSLStrategyAdapter):
                return [_norm_scope(s) for s in dsl_effective_sessions(strat.spec)]
        except KeyError:
            pass
    return [_norm_scope(spec.session_window)]


def _sessions_conflict(prop_sessions: List[str], rule_session: str) -> bool:
    # Empty list = the family can never trade (legacy empty SESSION_FILTER) -> nothing to block.
    return any(_session_conflicts_with_dont_rule(ps, rule_session) for ps in prop_sessions)


def format_dont_rules_hard_constraints(
    rules: List[OperatorRule],
    target_symbol: str,
    target_setup: Optional[str] = None,
    *,
    max_chars: int = 700,
) -> str:
    """Format active DONT rules relevant to `target_symbol` as compact hard-constraint lines for Gemini."""
    nsym = _norm_symbol(target_symbol)
    nsetup = _norm_scope(target_setup) if target_setup else "ALL"
    lines: List[str] = []
    for r in rules:
        if not getattr(r, "active", True) or str(getattr(r, "rule_type", "")).upper() != "DONT":
            continue
        rp = _norm_symbol(getattr(r, "scope_pair", "ALL"))
        rs = _norm_scope(getattr(r, "scope_setup", "ALL"))
        rsess = _norm_scope(getattr(r, "scope_session", "ALL"))
        if rp != "ALL" and rp != nsym:
            continue
        if target_setup and rs != "ALL" and rs != nsetup and rs not in nsetup:
            continue
        lines.append(f"- DO NOT USE pair={rp} setup={rs} session={rsess}: {str(r.rule_text or '')[:80]}")
    if not lines:
        return "- None for this symbol."
    out = "\n".join(lines)
    return out[:max_chars]


def _repair_spec_locally_against_dont_rules(
    spec: CombinationSpec,
    dont_rules: List[OperatorRule],
    *,
    custom_python_code: Optional[str] = None,
) -> Tuple[CombinationSpec, bool, Optional[str]]:
    """Attempt one deterministic local repair (session/HTF/trail) so a valid LLM idea isn't wasted on a DONT conflict."""
    blocked, reason, _ = evaluate_operator_dont_rules(spec, dont_rules, custom_python_code=custom_python_code)
    if not blocked:
        return spec, False, None

    # Try narrowing session_window first (most common avoidable conflict: ALL vs banned LONDON/ASIA)
    for alt_sess in ("LONDON", "NY", "LONDON_NY_OVERLAP", "ASIA"):
        if alt_sess == spec.session_window:
            continue
        cand = CombinationSpec(
            strategy_id=spec.strategy_id,
            strategy_params=dict(spec.strategy_params),
            symbol=spec.symbol,
            signal_tf=spec.signal_tf,
            trigger_tf=spec.trigger_tf,
            htf_filter=spec.htf_filter,
            session_window=alt_sess,
            days_of_week=list(spec.days_of_week),
            news_filter=dict(spec.news_filter),
            entry_rule=dict(spec.entry_rule),
            sl_rule=dict(spec.sl_rule),
            tp_rule=dict(spec.tp_rule),
            exit_profile=dict(spec.exit_profile),
            regime_filter=dict(spec.regime_filter),
        )
        b2, _, _ = evaluate_operator_dont_rules(cand, dont_rules, custom_python_code=custom_python_code)
        if not b2:
            return cand, False, None
    return spec, True, reason


def evaluate_operator_dont_rules(
    spec: CombinationSpec,
    rules: List[OperatorRule],
    *,
    custom_python_code: Optional[str] = None,
    effective_sessions: Optional[List[str]] = None,
) -> Tuple[bool, Optional[str], Optional[int]]:
    """Deterministically check a candidate spec against all active `DONT` operator rules.

    Returns `(blocked, reason, matched_rule_id)`.
    Called strictly BEFORE any factory evaluation so forbidden specs consume ZERO trials.
    Session scoping uses the EFFECTIVE session set (see `_resolve_effective_sessions`), so an AI DSL
    family with session_window=ALL + SESSION_FILTER[LONDON] is not blocked by a DONT-ASIA rule.
    """
    prop_pair = _norm_symbol(spec.symbol)
    prop_setup = _norm_scope(spec.strategy_id)
    prop_sessions = _resolve_effective_sessions(spec, effective_sessions)
    spec_dict = spec.to_canonical_dict()
    spec_blob = (json.dumps(spec_dict, sort_keys=True) + " " + (custom_python_code or "")).lower()
    spec_dict["_effective_sessions"] = prop_sessions  # read by _constraint_hits("session", ...)

    for rule in rules:
        if not getattr(rule, "active", True):
            continue
        if str(getattr(rule, "rule_type", "DONT")).upper() != "DONT":
            continue

        r_pair = _norm_symbol(getattr(rule, "scope_pair", "ALL"))
        r_setup = _norm_scope(getattr(rule, "scope_setup", "ALL"))
        r_session = _norm_scope(getattr(rule, "scope_session", "ALL"))

        # Check scope applicability (also honor auto-parsed scope inside matcher_json if DB column was left ALL)
        matcher_raw = getattr(rule, "matcher_json", None)
        parsed_matcher_obj: Optional[Dict[str, Any]] = None
        if matcher_raw:
            try:
                _m = json.loads(matcher_raw) if isinstance(matcher_raw, str) else dict(matcher_raw)
                if isinstance(_m, dict) and _m:
                    parsed_matcher_obj = _m
                    if r_pair == "ALL" and _m.get("scope_pair"):
                        r_pair = _norm_symbol(str(_m["scope_pair"]))
                    if r_setup == "ALL" and _m.get("scope_setup"):
                        r_setup = _norm_scope(str(_m["scope_setup"]))
                    if r_session == "ALL" and _m.get("scope_session"):
                        r_session = _norm_scope(str(_m["scope_session"]))
            except Exception:
                parsed_matcher_obj = None

        if r_pair != "ALL" and r_pair != prop_pair:
            continue
        if r_setup != "ALL" and (r_setup != prop_setup and r_setup not in prop_setup):
            continue
        if not _sessions_conflict(prop_sessions, r_session):
            continue

        # 1. Explicit structured matcher_json if provided
        has_matcher = False
        if parsed_matcher_obj:
            has_matcher = True
            if _matcher_hits(spec_dict, spec_blob, parsed_matcher_obj):
                return (
                    True,
                    f"OPERATOR_DONT_RULE#{rule.id}: {rule.rule_text}",
                    int(rule.id),
                )

        # 2. If the rule has specific scope (pair/setup/session) without sub-matcher constraints,
        #    or mentions specific spec tokens in rule_text, apply deterministic matching!
        text_l = str(rule.rule_text or "").lower()
        has_specific_scope = (r_pair != "ALL") or (r_setup != "ALL") or (r_session != "ALL")

        # Check explicit technical token constraints mentioned in rule_text
        token_constraints = _extract_text_constraints(text_l)
        if token_constraints:
            if any(_constraint_hits(spec_dict, spec_blob, c) for c in token_constraints):
                return (
                    True,
                    f"OPERATOR_DONT_RULE#{rule.id}: {rule.rule_text}",
                    int(rule.id),
                )
            # If rule had specific technical tokens AND none hit, don't block unrelated specs in same pair
            continue

        if not has_matcher and has_specific_scope:
            return (
                True,
                f"OPERATOR_DONT_RULE#{rule.id}: {rule.rule_text}",
                int(rule.id),
            )

    return False, None, None


def _matcher_hits(spec_dict: Dict[str, Any], spec_blob: str, matcher: Dict[str, Any]) -> bool:
    if matcher.get("scope_block_all") is True:
        return True
    ext_c = matcher.get("extracted_constraints")
    if isinstance(ext_c, dict):
        for kind, vals in ext_c.items():
            val_list = vals if isinstance(vals, list) else [vals]
            if any(_constraint_hits(spec_dict, spec_blob, (str(kind), str(val))) for val in val_list):
                return True
    for k, v in matcher.items():
        if k == "trail_mode" and str(spec_dict.get("exit_profile", {}).get("trail_mode", "")).upper() == str(v).upper():
            return True
        if k == "htf_filter" and str(spec_dict.get("htf_filter", "")).upper() == str(v).upper():
            return True
        if k == "signal_tf" and str(spec_dict.get("signal_tf", "")).upper() == str(v).upper():
            return True
        if k == "entry_type" and str(spec_dict.get("entry_rule", {}).get("entry_type", "")).upper() == str(v).upper():
            return True
        if k == "sl_mode" and str(spec_dict.get("sl_rule", {}).get("sl_mode", "")).upper() == str(v).upper():
            return True
        if k == "min_atr_mult" and float(spec_dict.get("sl_rule", {}).get("atr_mult", 99.0)) < float(v):
            return True
        if k == "max_atr_mult" and float(spec_dict.get("sl_rule", {}).get("atr_mult", 0.0)) > float(v):
            return True
        if k == "forbidden_keywords":
            kws = v if isinstance(v, list) else [v]
            if any(str(kw).lower() in spec_blob for kw in kws if str(kw).strip()):
                return True
    return False


def _extract_text_constraints(text_l: str) -> List[Tuple[str, str]]:
    """Extract deterministic technical constraints from natural-language DONT rule text."""
    constraints: List[Tuple[str, str]] = []
    # Timeframes
    for tf in ("m1", "m5", "m15", "m30", "h1", "h4"):
        if re.search(rf"\b{tf}\b", text_l):
            constraints.append(("signal_tf", tf.upper()))
    # Trail modes
    for tm in ("hwm_tiers", "atr_chandelier", "swing_pivot", "parabolic_step"):
        if tm in text_l or tm.replace("_", " ") in text_l:
            constraints.append(("trail_mode", tm.upper()))
    if "no trail" in text_l or "without trail" in text_l or "trail_mode=none" in text_l:
        constraints.append(("trail_mode", "NONE"))
    # HTF filter
    if "without htf" in text_l or "no htf" in text_l or "htf_filter=none" in text_l or "unfiltered" in text_l:
        constraints.append(("htf_filter", "NONE"))
    # Entry types
    if "limit order" in text_l or "limit entries" in text_l:
        constraints.append(("entry_type", "LIMIT"))
    if "market order" in text_l or "market entries" in text_l:
        constraints.append(("entry_type", "MARKET"))
    # Strategy families
    for sid in ("liquidity_sweep", "session_breakout", "ema_pullback", "volatility_squeeze"):
        if sid in text_l or sid.replace("_", " ") in text_l:
            constraints.append(("strategy_substr", sid))
    # Sessions mentioned in text even if scope_session was left ALL
    if re.search(r"\basia(n)?\b", text_l):
        constraints.append(("session", "ASIA"))
    if re.search(r"\blondon\b", text_l) and "overlap" not in text_l:
        constraints.append(("session", "LONDON"))
    if re.search(r"\bny\b|\bnew york\b", text_l) and "overlap" not in text_l:
        constraints.append(("session", "NY"))
    if "overlap" in text_l:
        constraints.append(("session", "LONDON_NY_OVERLAP"))
    # Weekend holding
    if "weekend" in text_l or "triple swap" in text_l:
        constraints.append(("weekend_hold", "TRUE"))
    return constraints


def _constraint_hits(spec_dict: Dict[str, Any], spec_blob: str, constraint: Tuple[str, str]) -> bool:
    kind, val = constraint
    if kind == "signal_tf":
        return str(spec_dict.get("signal_tf", "")).upper() == val
    if kind == "trail_mode":
        return str(spec_dict.get("exit_profile", {}).get("trail_mode", "")).upper() == val
    if kind == "htf_filter":
        return str(spec_dict.get("htf_filter", "")).upper() == val
    if kind == "entry_type":
        return str(spec_dict.get("entry_rule", {}).get("entry_type", "")).upper() == val
    if kind == "strategy_substr":
        return val in str(spec_dict.get("strategy_id", "")).lower()
    if kind == "session":
        sessions = spec_dict.get("_effective_sessions")
        if sessions is None:
            sessions = [str(spec_dict.get("session_window", "ALL"))]
        return _sessions_conflict(list(sessions), val)
    if kind == "weekend_hold":
        return not bool(spec_dict.get("exit_profile", {}).get("weekend_triple_swap_exit", True))
    return False


def parse_operator_rule_matcher(
    *,
    rule_text: str,
    rule_type: str = "DONT",
    scope_pair: str = "ALL",
    scope_setup: str = "ALL",
    scope_session: str = "ALL",
    explicit_matcher: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Parse an operator rule into a transparent, deterministic `matcher_json` object for preview & confirmation."""
    rt = str(rule_type or "DONT").strip().upper()
    sp = (scope_pair or "ALL").strip().upper() or "ALL"
    ss = (scope_setup or "ALL").strip() or "ALL"
    ses = (scope_session or "ALL").strip().upper() or "ALL"
    text_l = str(rule_text or "").lower()
    extracted = _extract_text_constraints(text_l)

    # Auto-detect pair mentioned in rule text when scope_pair dropdown was left ALL
    if sp == "ALL":
        known_pairs = (
            "GOLD#", "SILVER#", "OILCASH#", "EURUSD#", "GBPUSD#", "USDJPY#",
            "USDCAD#", "AUDUSD#", "GBPJPY#", "BTCUSD#", "ETHUSD#", "SOLUSD#", "XRPUSD#",
        )
        for kp in known_pairs:
            base = kp.rstrip("#").lower()
            if re.search(rf"\b{re.escape(base)}#?(?=\b|\s|$|[.,;:])", text_l):
                sp = kp
                break

    matcher: Dict[str, Any] = {
        "rule_type": rt,
        "scope_pair": sp,
        "scope_setup": ss,
        "scope_session": ses,
    }
    if extracted:
        by_kind: Dict[str, List[str]] = {}
        for kind, val in extracted:
            by_kind.setdefault(kind, [])
            if val not in by_kind[kind]:
                by_kind[kind].append(val)
        matcher["extracted_constraints"] = by_kind
        # Flatten single-valued technical constraints for direct execution clarity
        for k in ("signal_tf", "trail_mode", "htf_filter", "entry_type"):
            if k in by_kind and len(by_kind[k]) == 1:
                matcher[k] = by_kind[k][0]
    else:
        has_specific = (_norm_symbol(sp) != "ALL") or (_norm_scope(ss) != "ALL") or (_norm_scope(ses) != "ALL")
        matcher["scope_block_all"] = bool(rt == "DONT" and has_specific)

    if explicit_matcher and isinstance(explicit_matcher, dict):
        for k, v in explicit_matcher.items():
            if v is not None and v != "":
                matcher[k] = v

    return matcher


def test_operator_rule_against_proposals(
    db: Session,
    *,
    rule_text: str,
    rule_type: str = "DONT",
    scope_pair: str = "ALL",
    scope_setup: str = "ALL",
    scope_session: str = "ALL",
    explicit_matcher: Optional[Dict[str, Any]] = None,
    limit: int = 200,
) -> Dict[str, Any]:
    """Dry-run an operator rule (draft or saved) against past `ai_strategy_proposals` and report what it blocks."""
    parsed = parse_operator_rule_matcher(
        rule_text=rule_text,
        rule_type=rule_type,
        scope_pair=scope_pair,
        scope_setup=scope_setup,
        scope_session=scope_session,
        explicit_matcher=explicit_matcher,
    )
    probe_rule = SimpleNamespace(
        id=0,
        active=True,
        rule_type=str(parsed.get("rule_type") or rule_type or "DONT").strip().upper(),
        rule_text=rule_text,
        scope_pair=str(parsed.get("scope_pair") or scope_pair or "ALL").strip().upper() or "ALL",
        scope_setup=str(parsed.get("scope_setup") or scope_setup or "ALL").strip() or "ALL",
        scope_session=str(parsed.get("scope_session") or scope_session or "ALL").strip().upper() or "ALL",
        matcher_json=json.dumps(parsed),
    )
    past = (
        db.query(AIStrategyProposal)
        .order_by(desc(AIStrategyProposal.id))
        .limit(max(1, min(500, int(limit))))
        .all()
    )
    blocked_list: List[Dict[str, Any]] = []
    checked = 0
    for p in past:
        try:
            raw = json.loads(p.spec_json or "{}")
            if not isinstance(raw, dict):
                continue
            spec, _, _ = coerce_proposal_to_combination_spec(
                raw,
                fallback_symbol=p.symbol,
                fallback_setup=p.setup_type,
                fallback_tf=p.timeframe,
            )
            checked += 1
            blocked, reason, _ = evaluate_operator_dont_rules(
                spec, [probe_rule], custom_python_code=p.custom_python_code
            )
            if blocked:
                blocked_list.append(
                    {
                        "proposal_id": p.id,
                        "symbol": p.symbol,
                        "timeframe": p.timeframe,
                        "setup_type": p.setup_type,
                        "session_window": spec.session_window,
                        "status": p.status,
                        "rationale": p.rationale,
                        "matched_reason": reason,
                    }
                )
        except Exception:
            continue

    return {
        "parsed_matcher": parsed,
        "total_checked": checked,
        "blocked_count": len(blocked_list),
        "blocked_proposals": blocked_list,
    }


# ==============================================================================
# NEAR-IDENTICAL SPEC DEDUPLICATION
# ==============================================================================

def _flatten_numeric_params(spec_dict: Dict[str, Any]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for section in ("strategy_params", "entry_rule", "sl_rule", "tp_rule", "exit_profile", "regime_filter"):
        sub = spec_dict.get(section)
        if isinstance(sub, dict):
            for k, v in sub.items():
                if isinstance(v, bool):
                    out[f"{section}.{k}"] = 1.0 if v else 0.0
                elif isinstance(v, (int, float)) and math.isfinite(float(v)):
                    out[f"{section}.{k}"] = float(v)
    return out


def _structural_signature(spec_dict: Dict[str, Any]) -> Tuple[Any, ...]:
    return (
        str(spec_dict.get("symbol", "")).upper(),
        str(spec_dict.get("signal_tf", "")).upper(),
        str(spec_dict.get("strategy_id", "")).lower(),
        str(spec_dict.get("htf_filter", "NONE")).upper(),
        str(spec_dict.get("session_window", "ALL")).upper(),
        str(spec_dict.get("entry_rule", {}).get("entry_type", "MARKET")).upper(),
        str(spec_dict.get("sl_rule", {}).get("sl_mode", "ATR_MULT")).upper(),
        str(spec_dict.get("tp_rule", {}).get("tp_mode", "FIXED_R")).upper(),
        str(spec_dict.get("exit_profile", {}).get("trail_mode", "HWM_TIERS")).upper(),
    )


def find_near_duplicate_spec(
    candidate: CombinationSpec,
    existing_specs: List[Dict[str, Any]],
    *,
    rel_tol: float = 0.05,
) -> Tuple[bool, Optional[str]]:
    """Return `(is_dup, reason)` if `candidate` is identical or near-identical to any prior spec."""
    cand_dict = candidate.to_canonical_dict()
    cand_hash = candidate.combo_hash
    cand_sig = _structural_signature(cand_dict)
    cand_nums = _flatten_numeric_params(cand_dict)

    for ex in existing_specs:
        if not isinstance(ex, dict):
            continue
        ex_hash = ex.get("combo_hash") or compute_combo_hash(ex)
        if ex_hash == cand_hash:
            return True, f"EXACT_DUPLICATE: Matches previously tested spec hash {cand_hash[:12]}."

        if _structural_signature(ex) != cand_sig:
            continue

        ex_nums = _flatten_numeric_params(ex)
        keys = set(cand_nums.keys()) | set(ex_nums.keys())
        if not keys:
            return True, "NEAR_DUPLICATE: Identical structural spec with no numeric differences."

        diffs: List[float] = []
        for k in keys:
            a = cand_nums.get(k, 0.0)
            b = ex_nums.get(k, 0.0)
            denom = max(abs(a), abs(b), 1.0)
            diffs.append(abs(a - b) / denom)
        max_diff = max(diffs) if diffs else 0.0
        if max_diff <= rel_tol:
            return (
                True,
                f"NEAR_DUPLICATE: Max normalized parameter delta {max_diff:.3f} <= {rel_tol:.2f} vs existing spec.",
            )

    return False, None


# ==============================================================================
# RESEARCH CONTEXT & PAIR x SETUP COVERAGE HEATMAP
# ==============================================================================

def _normalize_fail_reason(raw: str) -> str:
    """Normalize raw factory fail reason strings (strip parenthetical numbers for clean histograms)."""
    s = str(raw or "").strip()
    if not s:
        return "UNKNOWN"
    # Strip trailing parenthetical numeric detail e.g. 'INSUFFICIENT_IS_TRADES (70 < 100)' -> 'INSUFFICIENT_IS_TRADES'
    head = s.split("(", 1)[0].strip()
    head = head.split(":", 1)[0].strip()
    return (head or s)[:64]


def compute_factory_fail_reason_histogram(db: Session) -> Dict[str, int]:
    """Aggregate normalized factory rejection reasons across latest IS/WF_OOS results per combination."""
    rows = (
        db.query(FactoryBacktestResult)
        .order_by(desc(FactoryBacktestResult.id))
        .all()
    )
    seen: Dict[Tuple[int, str], FactoryBacktestResult] = {}
    for r in rows:
        key = (int(r.combination_id), str(r.window_type))
        if key not in seen:
            seen[key] = r

    counts: Dict[str, int] = {}
    # Deduplicate per combination so IS + WF_OOS carrying the same reason don't double-count one combo
    combo_reasons: Dict[int, set] = {}
    for (cid, _wtype), r in seen.items():
        try:
            reasons = json.loads(r.fail_reasons_json or "[]")
        except Exception:
            reasons = []
        if not isinstance(reasons, list):
            continue
        bucket = combo_reasons.setdefault(cid, set())
        for raw in reasons:
            norm = _normalize_fail_reason(raw)
            if norm:
                bucket.add(norm)

    for reason_set in combo_reasons.values():
        for reason in reason_set:
            counts[reason] = counts.get(reason, 0) + 1

    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def build_pair_setup_heatmap(
    db: Session,
    *,
    pairs: List[str],
    setups: List[str],
    allow_cross_asset: bool = False,
) -> List[Dict[str, Any]]:
    """Build pair x setup coverage map with best validated expectancy (>=100 trades only) + per-reason histogram."""
    combos = db.query(Combination).all()
    combo_ids = [c.id for c in combos]

    latest_lc: Dict[int, CombinationLifecycle] = {}
    if combo_ids:
        for lc in (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id.in_(combo_ids))
            .order_by(desc(CombinationLifecycle.id))
            .all()
        ):
            if lc.combination_id not in latest_lc:
                latest_lc[lc.combination_id] = lc

    latest_res: Dict[int, Dict[str, FactoryBacktestResult]] = {}
    if combo_ids:
        for r in (
            db.query(FactoryBacktestResult)
            .filter(FactoryBacktestResult.combination_id.in_(combo_ids))
            .order_by(desc(FactoryBacktestResult.id))
            .all()
        ):
            d = latest_res.setdefault(r.combination_id, {})
            if r.window_type not in d:
                d[r.window_type] = r

    proposals = db.query(AIStrategyProposal).all()
    prop_counts: Dict[Tuple[str, str], int] = {}
    for p in proposals:
        key = (_norm_symbol(p.symbol), str(p.setup_type).lower())
        prop_counts[key] = prop_counts.get(key, 0) + 1

    # Group combinations by (norm_symbol, strategy_id)
    by_cell: Dict[Tuple[str, str], List[Combination]] = {}
    for c in combos:
        key = (_norm_symbol(c.symbol), str(c.strategy_id).lower())
        by_cell.setdefault(key, []).append(c)

    cells: List[Dict[str, Any]] = []
    for sym in pairs:
        nsym = _norm_symbol(sym)
        for setup in setups:
            nsetup = str(setup).lower()
            cell_combos = by_cell.get((nsym, nsetup), [])
            best_exp: Optional[float] = None
            best_score: Optional[float] = None
            best_pf: Optional[float] = None
            best_trades = 0
            best_is_trades = 0
            best_oos_trades = 0
            best_window: Optional[str] = None
            best_status = "UNTESTED"
            best_combo_id: Optional[int] = None
            passed_count = 0
            any_insufficient = False
            cell_fail_hist: Dict[str, int] = {}

            for c in cell_combos:
                lc = latest_lc.get(c.id)
                st = lc.status.upper() if lc else "CANDIDATE"
                if st in ("BACKTEST_PASSED", "VALIDATED", "SHADOW", "DEMO", "LIVE_SMALL", "LIVE"):
                    passed_count += 1
                wmap = latest_res.get(c.id, {})
                # Collect deduplicated normalized failure reasons for this combination
                c_reasons: set = set()
                for _wres in wmap.values():
                    try:
                        for raw_r in json.loads(_wres.fail_reasons_json or "[]"):
                            c_reasons.add(_normalize_fail_reason(raw_r))
                    except Exception:
                        pass
                for nr in c_reasons:
                    cell_fail_hist[nr] = cell_fail_hist.get(nr, 0) + 1

                wf = wmap.get("WF_OOS")
                is_r = wmap.get("IS")
                is_t = int(is_r.trades or 0) if is_r is not None else 0
                oos_t = int(wf.trades or 0) if wf is not None else 0
                ev_trades = max(is_t, oos_t)

                # Always pull trades, expectancy and PF strictly from the SAME window
                src = wf if (wf is not None and oos_t > 0) else (is_r if is_r is not None else wf)
                src_win = "WF_OOS" if (src is wf and wf is not None) else ("IS" if src is is_r and is_r is not None else None)
                src_trades = int(src.trades or 0) if src is not None else 0

                if ev_trades < MIN_EVIDENCE_TRADES:
                    any_insufficient = True
                    if src_trades >= best_trades:
                        best_trades = src_trades
                        best_is_trades = is_t
                        best_oos_trades = oos_t
                        best_window = src_win
                    if best_status == "UNTESTED":
                        best_status = "INSUFFICIENT_EVIDENCE"
                    continue
                if src is not None:
                    exp_r = float(src.expectancy_r)
                    sc = float(src.score)
                    if best_exp is None or exp_r > best_exp:
                        best_exp = round(exp_r, 4)
                        best_score = round(sc, 4)
                        best_pf = cap_profit_factor(src.profit_factor)
                        best_trades = src_trades
                        best_is_trades = is_t
                        best_oos_trades = oos_t
                        best_window = src_win
                        best_status = st
                        best_combo_id = c.id

            sorted_hist = dict(sorted(cell_fail_hist.items(), key=lambda kv: (-kv[1], kv[0])))
            top_fail = next(iter(sorted_hist.keys()), None)
            compatible = is_setup_compatible_with_symbol(sym, setup, allow_cross_asset=allow_cross_asset)
            cells.append(
                {
                    "symbol": sym.upper(),
                    "setup_type": setup,
                    "asset_class": infer_symbol_asset_class(sym),
                    "asset_mismatch": not compatible,
                    "trials": len(cell_combos),
                    "proposals": prop_counts.get((nsym, nsetup), 0),
                    "passed_count": passed_count,
                    "best_expectancy_r": best_exp,
                    "best_score": best_score,
                    "best_profit_factor": best_pf,
                    "best_trades": best_trades,
                    "best_is_trades": best_is_trades,
                    "best_oos_trades": best_oos_trades,
                    "metrics_window": best_window,
                    "best_status": ("ASSET_MISMATCH" if not compatible else best_status),
                    "best_combination_id": best_combo_id,
                    "insufficient_evidence": (best_exp is None and (len(cell_combos) > 0 or any_insufficient)),
                    "fail_reason_histogram": sorted_hist,
                    "top_fail_reason": top_fail,
                }
            )

    return cells


def build_research_context(
    db: Session,
    *,
    pairs: List[str],
    setups: List[str],
    max_leaderboard: int = 8,
    max_failures: int = 12,
) -> Dict[str, Any]:
    """Assemble full structured context for the next AI Strategy Lab proposal."""
    heatmap = build_pair_setup_heatmap(db, pairs=pairs, setups=setups)

    # 1. Leaderboard (>=100 trades only)
    combos = db.query(Combination).order_by(desc(Combination.id)).limit(200).all()
    combo_ids = [c.id for c in combos]
    lc_map: Dict[int, str] = {}
    if combo_ids:
        for lc in (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id.in_(combo_ids))
            .order_by(desc(CombinationLifecycle.id))
            .all()
        ):
            if lc.combination_id not in lc_map:
                lc_map[lc.combination_id] = lc.status.upper()

    wf_rows = (
        db.query(FactoryBacktestResult)
        .filter(
            FactoryBacktestResult.combination_id.in_(combo_ids) if combo_ids else False,
            FactoryBacktestResult.window_type == "WF_OOS",
        )
        .order_by(desc(FactoryBacktestResult.id))
        .all()
        if combo_ids
        else []
    )
    wf_by_combo: Dict[int, FactoryBacktestResult] = {}
    for r in wf_rows:
        if r.combination_id not in wf_by_combo:
            wf_by_combo[r.combination_id] = r

    leaderboard: List[Dict[str, Any]] = []
    failed_runs: List[Dict[str, Any]] = []

    for c in combos:
        wf = wf_by_combo.get(c.id)
        st = lc_map.get(c.id, "CANDIDATE")
        if wf is not None and int(wf.trades or 0) >= MIN_EVIDENCE_TRADES and bool(wf.passed):
            leaderboard.append(
                {
                    "combination_id": c.id,
                    "symbol": c.symbol,
                    "signal_tf": c.signal_tf,
                    "strategy_id": c.strategy_id,
                    "session_window": c.session_window,
                    "htf_filter": c.htf_filter,
                    "status": st,
                    "score": float(wf.score),
                    "expectancy_r": float(wf.expectancy_r),
                    "profit_factor": cap_profit_factor(wf.profit_factor),
                    "trades": int(wf.trades),
                    "params": json.loads(c.params_json or "{}"),
                    "exit_profile": json.loads(c.exit_profile_json or "{}"),
                }
            )
        elif wf is not None and (not bool(wf.passed) or st in ("REJECTED", "INSUFFICIENT_DATA")):
            failed_runs.append(
                {
                    "combination_id": c.id,
                    "symbol": c.symbol,
                    "signal_tf": c.signal_tf,
                    "strategy_id": c.strategy_id,
                    "session_window": c.session_window,
                    "trades": int(wf.trades),
                    "expectancy_r": float(wf.expectancy_r),
                    "fail_reasons": json.loads(wf.fail_reasons_json or "[]"),
                }
            )

    leaderboard.sort(key=lambda x: x["score"], reverse=True)
    leaderboard = leaderboard[:max_leaderboard]

    # Also include recent FactoryRun gate summaries
    recent_factory_runs = db.query(FactoryRun).order_by(desc(FactoryRun.id)).limit(8).all()
    run_summaries = [
        {
            "run_id": r.id,
            "symbol": r.symbol,
            "timeframe": r.timeframe,
            "strategy_family": r.strategy_family,
            "n_trials": r.n_trials,
            "total_trials_cumulative": r.total_trials_cumulative,
            "gate_summary": json.loads(r.gate_summary_json or "{}"),
        }
        for r in recent_factory_runs
    ]

    # 2. Active operator rules (DO & DONT)
    active_rules = db.query(OperatorRule).filter(OperatorRule.active == True).order_by(desc(OperatorRule.id)).all()  # noqa: E712
    operator_rules_ctx = [
        {
            "id": r.id,
            "rule_type": r.rule_type,
            "scope_pair": r.scope_pair,
            "scope_setup": r.scope_setup,
            "scope_session": r.scope_session,
            "rule_text": r.rule_text,
        }
        for r in active_rules
    ]

    # 3. Operator rejections (feed directly into next generation prompt!)
    rejected_props = (
        db.query(AIStrategyProposal)
        .filter(AIStrategyProposal.operator_review_status == "REJECTED")
        .order_by(desc(AIStrategyProposal.id))
        .limit(10)
        .all()
    )
    operator_rejections = [
        {
            "proposal_id": p.id,
            "symbol": p.symbol,
            "timeframe": p.timeframe,
            "setup_type": p.setup_type,
            "rejection_reason": p.operator_review_reason or "Rejected by operator",
            "rationale": p.rationale,
        }
        for p in rejected_props
    ]

    return {
        "leaderboard": leaderboard,
        "failed_runs": failed_runs[:max_failures],
        "recent_factory_runs": run_summaries,
        "operator_rules": operator_rules_ctx,
        "operator_rejections": operator_rejections,
        "coverage_heatmap": heatmap,
    }


# ==============================================================================
# STRATEGY GENERATOR (LLM + Deterministic Fallback)
# ==============================================================================

class LLMProposalError(RuntimeError):
    """Raised when an LLM strategy-generation call fails, times out, or returns invalid JSON.

    Callers MUST NOT retry in a tight loop: log error, consume 0 trials, and apply backoff.
    """

    def __init__(
        self,
        code: str,
        message: str,
        model_id: Optional[str] = None,
        error_class: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.error_class = error_class or code
        self.message = message
        self.model_id = model_id


def classify_llm_api_exception(exc: Exception) -> str:
    """Classify an LLM transport/API exception into a clean error class for budgets & dashboards."""
    msg = str(exc or "").lower()
    if "certificate" in msg or "ssl" in msg or "tls" in msg:
        return "LLM_SSL_ERROR"
    if "429" in msg or "resource_exhausted" in msg or "quota" in msg or "rate limit" in msg:
        return "LLM_RATE_LIMIT_429"
    if "503" in msg or "unavailable" in msg or "overloaded" in msg:
        return "LLM_SERVICE_503"
    if "timeout" in msg or "timed out" in msg or "deadline" in msg:
        return "LLM_TIMEOUT"
    if "api_key_invalid" in msg or "401" in msg or "403" in msg or "permission" in msg:
        return "LLM_AUTH_ERROR"
    return "LLM_API_ERROR"


MAX_RESEARCH_PROMPT_CHARS = 3500
# The DSL catalog plus the output example alone exceed 3500, so the new-setup prompt needs its own limit
MAX_NEW_SETUP_PROMPT_CHARS = 5000
MAX_FOCUS_PROMPT_CHARS = 6000  # the breakout-retest focus adds its own rules and a longer example
MAX_RESEARCH_OUTPUT_TOKENS = 1500
_LLM_PROMPT_CACHE: Dict[str, Dict[str, Any]] = {}
_LLM_PROMPT_CACHE_MAX = 256


class StrategyGenerator:
    """Proposes next research specs over the existing Strategy protocol using context & operator rules."""

    def __init__(self, *, use_llm: bool = True, timeout_sec: Optional[float] = None) -> None:
        self.use_llm = use_llm
        self.timeout_sec = float(timeout_sec) if timeout_sec is not None else float(settings.LLM_REQUEST_TIMEOUT_SEC)

    def _build_prompt(
        self,
        *,
        target_symbol: str,
        target_setup: str,
        target_tf: str,
        context: Dict[str, Any],
        parent_proposal: Optional[AIStrategyProposal] = None,
        existing_hashes_count: int = 0,
        dont_rules: Optional[List[OperatorRule]] = None,
        pair_summary: str = "",
    ) -> str:
        strat = get_strategy(target_setup)
        schema_json = json.dumps(strat.params_schema, separators=(",", ":"), sort_keys=True)[:650]
        parent_block = ""
        if parent_proposal is not None:
            parent_block = (
                f"PARENT #{parent_proposal.id}: {str(parent_proposal.spec_json or '')[:260]}\n"
            )
        dont_block = format_dont_rules_hard_constraints(
            dont_rules or [], target_symbol=target_symbol, target_setup=target_setup, max_chars=450
        )
        summary_block = f"MEMORY:\n{pair_summary[:600]}\n" if pair_summary else ""
        top_lb = json.dumps(context.get("leaderboard", [])[:2], separators=(",", ":"), default=str)[:300]

        from backend.app.core.risk_engine import (
            MIN_TP1_RR_SCALP,
            MIN_TP1_RR_SWING,
            MIN_TP2_RR_SCALP,
            MIN_TP2_RR_SWING,
        )
        _rr_line = (
            f"NET_RR_FLOORS (after spread): SCALP tp1_r>={MIN_TP1_RR_SCALP:.2f} (set >= {MIN_TP1_RR_SCALP+0.15:.2f}), "
            f"tp2_r>={MIN_TP2_RR_SCALP:.2f}; SWING tp1_r>={MIN_TP1_RR_SWING:.2f} (set >= {MIN_TP1_RR_SWING+0.15:.2f}), "
            f"tp2_r>={MIN_TP2_RR_SWING:.2f}.\n"
        )
        prompt = (
            "Quant researcher: return STRICT RAW JSON ONLY (no fences) for ONE strategy spec.\n"
            f"TARGET: symbol={target_symbol} strategy_id={target_setup} signal_tf={target_tf} prior={existing_hashes_count}\n"
            f"{_rr_line}"
            f"PARAMS_SCHEMA: {schema_json}\n"
            f"{parent_block}"
            f"{summary_block}"
            f"TOP_PASSING: {top_lb}\n"
            "HARD_DONT_RULES (NEVER VIOLATE):\n"
            f"{dont_block}\n"
            "VALID: htf_filter=NONE|H1|H4|CONSENSUS; session_window=ALL|ASIA|LONDON|NY|LONDON_NY_OVERLAP; "
            "trail_mode=NONE|ATR_CHANDELIER|SWING_PIVOT|HWM_TIERS|PARABOLIC_STEP.\n"
            "JSON_FORMAT:\n"
            f'{{"symbol":"{target_symbol}","signal_tf":"{target_tf}","trigger_tf":"{target_tf}","strategy_id":"{target_setup}",'
            '"strategy_params":{},"htf_filter":"H1","session_window":"LONDON",'
            '"entry_rule":{"entry_type":"MARKET","max_entry_drift_atr":0.15,"limit_ttl_bars":12},'
            '"sl_rule":{"sl_mode":"ATR_MULT","atr_tf":"M15","atr_mult":1.5,"sl_buffer_atr":0.2},'
            '"tp_rule":{"tp_mode":"FIXED_R","tp1_r":1.5,"tp2_r":2.5,"partial_pct_at_tp1":70},'
            '"exit_profile":{"trail_mode":"HWM_TIERS","be_trigger_r":0.6,"be_offset_r":0.05,"partial_pct_at_tp1":70,"time_stop_bars":0,"weekend_triple_swap_exit":true},'
            '"regime_filter":{"regime":"ANY","vol_pct_min":0,"vol_pct_max":100},"rationale":"brief hypothesis"}'
        )
        return prompt[:MAX_RESEARCH_PROMPT_CHARS]

    def _call_llm(
        self,
        db: Session,
        prompt: str,
        *,
        symbol: str = "GLOBAL",
        call_purpose: str = "AI_STRATEGY_GEN",
    ) -> Optional[Dict[str, Any]]:
        """Invoke `LLM_REASONING_MODEL` with prompt-hash cache, hard timeout, strict JSON parsing, and daily token logging.

        Returns `None` ONLY when `use_llm=False` or no API key is configured.
        Raises `LLMProposalError` on timeout, API exception, empty body, or invalid JSON (zero tight retries).
        """
        if not self.use_llm:
            return None

        prompt_hash = hashlib.sha256(f"{call_purpose}:{prompt}".encode("utf-8")).hexdigest()
        cached = _LLM_PROMPT_CACHE.get(prompt_hash)
        if cached is not None:
            self._last_llm_model_used = f"{cached.get('_cached_model', 'gemini')}:cached"
            return json.loads(json.dumps(cached["payload"]))

        from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
        from backend.app.ai_brain.usage_tracker import record_gemini_usage

        client, decision_model = gemini_supervisor.get_client(db=db)
        if client is None:
            return None

        reasoning_model = (decision_model or settings.LLM_REASONING_MODEL or "gemini-3.8-flash").strip().removeprefix("models/")
        self._last_llm_model_used = reasoning_model
        t0 = time.perf_counter()

        from google.genai import types as genai_types

        gen_cfg = genai_types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.35,
            max_output_tokens=MAX_RESEARCH_OUTPUT_TOKENS,
            thinking_config=genai_types.ThinkingConfig(thinking_budget=256),
        )

        def _invoke():
            return client.models.generate_content(
                model=reasoning_model,
                contents=prompt,
                config=gen_cfg,
            )

        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(_invoke)
        try:
            resp = future.result(timeout=max(0.1, float(self.timeout_sec)))
        except FuturesTimeoutError:
            future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
            raise LLMProposalError(
                "LLM_TIMEOUT",
                f"LLM call to '{reasoning_model}' timed out after {self.timeout_sec:.1f}s.",
                model_id=reasoning_model,
                error_class="LLM_TIMEOUT",
            )
        except Exception as exc:
            executor.shutdown(wait=False, cancel_futures=True)
            err_cls = classify_llm_api_exception(exc)
            raise LLMProposalError(
                err_cls,
                f"LLM call to '{reasoning_model}' failed: {exc}",
                model_id=reasoning_model,
                error_class=err_cls,
            )
        else:
            executor.shutdown(wait=False)

        latency_ms = int((time.perf_counter() - t0) * 1000)
        try:
            record_gemini_usage(
                db=db,
                model_id=reasoning_model,
                call_purpose=call_purpose,
                response=resp,
                latency_ms=latency_ms,
                symbol=symbol,
            )
        except Exception as log_exc:
            logger.debug(f"Could not log LLM usage: {log_exc}")

        txt = (getattr(resp, "text", None) or "").strip()
        if not txt:
            raise LLMProposalError(
                "LLM_EMPTY_RESPONSE",
                f"LLM '{reasoning_model}' returned empty response.",
                model_id=reasoning_model,
                error_class="LLM_EMPTY_RESPONSE",
            )
        if txt.startswith("```"):
            txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.DOTALL).strip()
        try:
            parsed = json.loads(txt)
        except Exception as json_exc:
            # One deterministic cleanup pass for trailing commas before } or ] (zero extra LLM calls)
            cleaned = re.sub(r",\s*([}\]])", r"\1", txt)
            try:
                parsed = json.loads(cleaned)
            except Exception:
                jmsg = str(json_exc).lower()
                is_trunc = (
                    "unterminated string" in jmsg
                    or ("expecting" in jmsg and len(txt) > 300 and not txt.rstrip().endswith("}"))
                )
                err_cls = "LLM_JSON_TRUNCATED" if is_trunc else "LLM_INVALID_JSON"
                raise LLMProposalError(
                    "LLM_INVALID_JSON",
                    f"LLM '{reasoning_model}' returned invalid JSON ({err_cls}): {json_exc}",
                    model_id=reasoning_model,
                    error_class=err_cls,
                )
        if not isinstance(parsed, dict):
            raise LLMProposalError(
                "LLM_INVALID_JSON",
                f"LLM '{reasoning_model}' returned JSON type {type(parsed).__name__}, expected object.",
                model_id=reasoning_model,
                error_class="LLM_INVALID_JSON",
            )
        if len(_LLM_PROMPT_CACHE) >= _LLM_PROMPT_CACHE_MAX:
            _LLM_PROMPT_CACHE.pop(next(iter(_LLM_PROMPT_CACHE)))
        _LLM_PROMPT_CACHE[prompt_hash] = {"payload": parsed, "_cached_model": reasoning_model}
        return json.loads(json.dumps(parsed))

    def _deterministic_propose(
        self,
        *,
        target_symbol: str,
        target_setup: str,
        target_tf: str,
        existing_specs: List[Dict[str, Any]],
        dont_rules: List[OperatorRule],
        do_rules: List[OperatorRule],
        attempt_index: int = 0,
    ) -> Dict[str, Any]:
        """Deterministic hypothesis builder used when Gemini is offline or produces a duplicate."""
        strat = get_strategy(target_setup)
        schema = strat.params_schema

        # Build candidate variations across sessions, HTF filters, exit profiles, and strategy params
        sessions = ["LONDON", "NY", "LONDON_NY_OVERLAP", "ALL", "ASIA"]
        htfs = ["H1", "H4", "CONSENSUS", "NONE"]
        trails = ["HWM_TIERS", "ATR_CHANDELIER", "SWING_PIVOT", "PARABOLIC_STEP"]
        sl_mults = [1.4, 1.8, 2.2, 1.2]
        tp_pairs = [(1.5, 2.5), (1.8, 3.0), (1.3, 2.2), (2.0, 3.5)]

        # Respect explicit DO-rule hints if any mention a session/HTF
        do_blob = " ".join(r.rule_text.lower() for r in do_rules)
        if "london" in do_blob and "overlap" not in do_blob:
            sessions = ["LONDON", "LONDON_NY_OVERLAP", "NY", "ALL"]
        elif "overlap" in do_blob:
            sessions = ["LONDON_NY_OVERLAP", "LONDON", "NY", "ALL"]

        total_variations = 24
        for offset in range(total_variations):
            idx = attempt_index + offset
            params: Dict[str, Any] = {}
            for k, pspec in sorted(schema.items()):
                ptype = pspec.get("type", "float")
                default = pspec.get("default")
                if ptype == "bool":
                    params[k] = bool(default) if (idx % 2 == 0) else (not bool(default))
                elif ptype == "choice":
                    choices = list(pspec.get("choices") or [default])
                    params[k] = choices[idx % len(choices)]
                elif ptype == "int":
                    lo = int(pspec.get("min", default))
                    hi = int(pspec.get("max", default))
                    step = max(1, int(pspec.get("step", 1)))
                    grid = list(range(lo, hi + 1, step))
                    params[k] = grid[idx % len(grid)] if grid else int(default)
                else:
                    lo = float(pspec.get("min", default))
                    hi = float(pspec.get("max", default))
                    step = float(pspec.get("step") or ((hi - lo) / 4.0 or 0.1))
                    n_steps = max(1, int(round((hi - lo) / max(step, 1e-6))))
                    val = lo + (idx % (n_steps + 1)) * step
                    params[k] = round(min(hi, max(lo, val)), 4)

            sess = sessions[idx % len(sessions)]
            htf = htfs[(idx // 2) % len(htfs)]
            trail = trails[(idx // 3) % len(trails)]
            sl_m = sl_mults[(idx // 4) % len(sl_mults)]
            tp1, tp2 = tp_pairs[(idx // 2) % len(tp_pairs)]

            raw = {
                "symbol": target_symbol,
                "signal_tf": target_tf,
                "trigger_tf": target_tf,
                "strategy_id": target_setup,
                "strategy_params": params,
                "htf_filter": htf,
                "session_window": sess,
                "entry_rule": {"entry_type": "MARKET", "trigger_tf": target_tf, "max_entry_drift_atr": 0.15, "limit_ttl_bars": 12},
                "sl_rule": {"sl_mode": "ATR_MULT", "atr_tf": target_tf, "atr_mult": sl_m, "sl_buffer_atr": 0.20},
                "tp_rule": {"tp_mode": "FIXED_R", "tp1_r": tp1, "tp2_r": tp2, "partial_pct_at_tp1": 70},
                "exit_profile": {
                    "trail_mode": trail,
                    "be_trigger_r": 0.60,
                    "be_offset_r": 0.05,
                    "partial_pct_at_tp1": 70,
                    "time_stop_bars": 0,
                    "weekend_triple_swap_exit": True,
                },
                "regime_filter": {"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0},
                "rationale": (
                    f"Systematic coverage exploration for {target_symbol} {target_tf} using {target_setup} "
                    f"(HTF={htf}, session={sess}, trail={trail}, SL={sl_m}x ATR, TP={tp1}R/{tp2}R)."
                ),
            }
            spec, _, _ = coerce_proposal_to_combination_spec(
                raw, fallback_symbol=target_symbol, fallback_setup=target_setup, fallback_tf=target_tf
            )
            blocked, _, _ = evaluate_operator_dont_rules(spec, dont_rules)
            if blocked:
                continue
            is_dup, _ = find_near_duplicate_spec(spec, existing_specs)
            if is_dup:
                continue
            return raw

        # Last fallback if every deterministic variation hit a rule/dedupe (caller will record FILTERED/DEDUPED)
        return {
            "symbol": target_symbol,
            "signal_tf": target_tf,
            "trigger_tf": target_tf,
            "strategy_id": target_setup,
            "strategy_params": {},
            "htf_filter": "H1",
            "session_window": "ALL",
            "rationale": f"Baseline coverage probe for {target_symbol} {target_tf} ({target_setup}).",
        }

    def generate_proposal(
        self,
        db: Session,
        *,
        target_symbol: str,
        target_setup: str,
        target_tf: str,
        pairs: List[str],
        setups: List[str],
        selection_reason: str,
        parent_proposal: Optional[AIStrategyProposal] = None,
        override_raw_spec: Optional[Dict[str, Any]] = None,
    ) -> AIStrategyProposal:
        """Generate, validate, rule-filter, deduplicate, and persist one `AIStrategyProposal`."""
        context = build_research_context(db, pairs=pairs, setups=setups)
        active_rules = db.query(OperatorRule).filter(OperatorRule.active == True).all()  # noqa: E712
        dont_rules = [r for r in active_rules if str(r.rule_type).upper() == "DONT"]
        do_rules = [r for r in active_rules if str(r.rule_type).upper() == "DO"]

        # Load existing specs from both Combinations and prior AIStrategyProposals for dedupe
        existing_specs: List[Dict[str, Any]] = []
        for c in db.query(Combination).filter(Combination.symbol == target_symbol.upper()).all():
            try:
                existing_specs.append(
                    {
                        "combo_hash": c.combo_hash,
                        "symbol": c.symbol,
                        "signal_tf": c.signal_tf,
                        "trigger_tf": c.trigger_tf,
                        "strategy_id": c.strategy_id,
                        "htf_filter": c.htf_filter,
                        "session_window": c.session_window,
                        "strategy_params": json.loads(c.params_json or "{}"),
                        "entry_rule": json.loads(c.entry_rule_json or "{}"),
                        "sl_rule": json.loads(c.sl_rule_json or "{}"),
                        "tp_rule": json.loads(c.tp_rule_json or "{}"),
                        "exit_profile": json.loads(c.exit_profile_json or "{}"),
                        "regime_filter": json.loads(c.regime_filter_json or "{}"),
                    }
                )
            except Exception:
                pass
        for p in (
            db.query(AIStrategyProposal)
            .filter(
                AIStrategyProposal.symbol == target_symbol.upper(),
                AIStrategyProposal.status.in_(["PROPOSED", "APPROVED", "RUNNING", "TESTED"]),
            )
            .all()
        ):
            try:
                d = json.loads(p.spec_json or "{}")
                if isinstance(d, dict):
                    d.setdefault("combo_hash", p.proposal_hash)
                    existing_specs.append(d)
            except Exception:
                pass

        raw_spec = override_raw_spec
        source_label = "OPERATOR" if override_raw_spec is not None else "TEMPLATE"
        llm_model_label = "OPERATOR" if override_raw_spec is not None else "TEMPLATE"
        if raw_spec is None:
            pair_summary = build_pair_research_summary(db, target_symbol.upper(), limit=20, max_chars=600)
            prompt = self._build_prompt(
                target_symbol=target_symbol,
                target_setup=target_setup,
                target_tf=target_tf,
                context=context,
                parent_proposal=parent_proposal,
                existing_hashes_count=len(existing_specs),
                dont_rules=dont_rules,
                pair_summary=pair_summary,
            )
            self._last_llm_model_used = None
            llm_spec = self._call_llm(db, prompt, symbol=target_symbol, call_purpose="AI_STRATEGY_GEN")
            if llm_spec is not None:
                raw_spec = llm_spec
                source_label = "LLM"
                llm_model_label = (
                    self._last_llm_model_used
                    or (settings.LLM_REASONING_MODEL or "gemini-3.6-flash").strip().removeprefix("models/")
                )
            else:
                source_label = "TEMPLATE"
                llm_model_label = "TEMPLATE"
                raw_spec = self._deterministic_propose(
                    target_symbol=target_symbol,
                    target_setup=target_setup,
                    target_tf=target_tf,
                    existing_specs=existing_specs,
                    dont_rules=dont_rules,
                    do_rules=do_rules,
                    attempt_index=len(existing_specs),
                )

        spec, custom_code, rationale = coerce_proposal_to_combination_spec(
            raw_spec,
            fallback_symbol=target_symbol,
            fallback_setup=target_setup,
            fallback_tf=target_tf,
        )

        # 1. Pre-test operator DONT rule filter (for LLM outputs, attempt local repair first; explicit override_raw_spec is strictly checked as-is)
        if override_raw_spec is None:
            spec, blocked, block_reason = _repair_spec_locally_against_dont_rules(
                spec, dont_rules, custom_python_code=custom_code
            )
        else:
            blocked, block_reason, _ = evaluate_operator_dont_rules(
                spec, dont_rules, custom_python_code=custom_code
            )
        status = "PROPOSED"
        filter_reason: Optional[str] = None
        if blocked:
            status = "FILTERED_BY_RULE"
            filter_reason = block_reason
        else:
            # 2. Research memory DSL-hash skip + near-identical spec deduplication (ZERO trials consumed if duplicate!)
            if is_dsl_hash_tested(db, spec.symbol, spec.signal_tf, spec.combo_hash):
                status = "DEDUPED"
                filter_reason = f"DSL_HASH_ALREADY_TESTED: {spec.combo_hash[:12]} already logged in strategy_research_log."
            else:
                is_dup, dup_reason = find_near_duplicate_spec(spec, existing_specs)
                if is_dup:
                    status = "DEDUPED"
                    filter_reason = dup_reason

        proposal = AIStrategyProposal(
            proposal_hash=spec.combo_hash,
            parent_id=parent_proposal.id if parent_proposal else raw_spec.get("parent_id"),
            symbol=spec.symbol,
            timeframe=spec.signal_tf,
            setup_type=target_setup,
            strategy_id=spec.strategy_id,
            spec_json=spec.canonical_json(),
            custom_python_code=custom_code,
            rationale=rationale,
            selection_reason=selection_reason,
            context_snapshot_json=json.dumps(
                {
                    "leaderboard_count": len(context["leaderboard"]),
                    "failed_runs_count": len(context["failed_runs"]),
                    "active_rules_count": len(context["operator_rules"]),
                    "operator_rejections_count": len(context["operator_rejections"]),
                }
            ),
            status=status,
            filter_reason=filter_reason,
            operator_review_status="PENDING",
            created_by=source_label,
            llm_model=llm_model_label,
            created_at_utc=now_utc(),
            updated_at_utc=now_utc(),
        )
        db.add(proposal)
        db.commit()
        db.refresh(proposal)
        return proposal

    def _build_new_setup_prompt(
        self,
        *,
        target_symbol: str,
        target_tf: str,
        context: Dict[str, Any],
        existing_setups: List[AIInventedSetup],
        dont_rules: Optional[List[OperatorRule]] = None,
        pair_summary: str = "",
        retest_style: Optional[str] = None,
    ) -> str:
        existing_names = [f"{s.name[:24]}({s.status})" for s in existing_setups[:8]]
        dont_block = format_dont_rules_hard_constraints(
            dont_rules or [], target_symbol=target_symbol, target_setup=None, max_chars=360
        )
        summary_block = f"MEMORY:\n{pair_summary[:600]}\n" if pair_summary else ""
        catalog_txt = build_dsl_catalog_prompt_text()
        existing_line = f"EXISTING: {', '.join(existing_names)}\n" if existing_names else ""
        from backend.app.core.risk_engine import (
            MIN_TP1_RR_SCALP,
            MIN_TP1_RR_SWING,
            MIN_TP2_RR_SCALP,
            MIN_TP2_RR_SWING,
        )
        _rr_line = (
            f"NET_RR_FLOORS (after spread): SCALP tp1_r>={MIN_TP1_RR_SCALP:.2f} (set >= {MIN_TP1_RR_SCALP+0.15:.2f}), "
            f"tp2_r>={MIN_TP2_RR_SCALP:.2f}; SWING tp1_r>={MIN_TP1_RR_SWING:.2f} (set >= {MIN_TP1_RR_SWING+0.15:.2f}), "
            f"tp2_r>={MIN_TP2_RR_SWING:.2f}.\n"
        )
        from backend.app.strategy_factory.setup_dsl import get_allowed_top_level_dsl_keys
        _allowed_keys_line = (
            f"ALLOWED_TOP_KEYS ONLY: {','.join(get_allowed_top_level_dsl_keys())} "
            "(FORBIDDEN: setup_name, setup_id, execution_tf, trade_mode, version, direction, comment).\n"
        )
        head = (
            "Quant researcher: invent ONE causal Building-Block DSL setup. STRICT RAW JSON ONLY (no code/fences).\n"
            f"TARGET: symbol={target_symbol} signal_tf={target_tf}; mode=SCALP|SWING; "
            f"{'prefer few, clean trades' if retest_style else 'aim for high trade frequency'}.\n"
            f"{breakout_retest.prompt_block(retest_style) if retest_style else ''}"
            f"{_rr_line}"
            f"{_allowed_keys_line}"
            f"HARD_DONT_RULES:\n{dont_block}\n"
        )
        schema = (
            f"{catalog_txt}\n"
            "Use only the parameter names listed above, exactly as spelled.\n"
            "OUTPUT_JSON:\n"
            f'{{"name":"Short name","symbol":"{target_symbol}","signal_tf":"{target_tf}","htf_filter":"H4",'
            '"session_window":"LONDON","entry_type":"MARKET","mode":"SCALP",'
            '"entry_trigger":{"kind":"SWEEP_RECLAIM","lookback":20,"wick_ratio_min":0.4},'
            '"filters":[{"kind":"ADX_MIN","period":14,"min_adx":18}],'
            '"sl_profile":{"sl_mode":"ATR_MULT","atr_period":14,"atr_mult":1.5},'
            '"tp_profile":{"tp_mode":"FIXED_R","tp1_r":1.5,"tp2_r":2.8,"partial_pct_at_tp1":50},'
            '"exit_profile":{"trail_mode":"ATR_CHANDELIER","be_trigger_r":0.8,"be_offset_r":0.05,"chandelier_atr_mult":2.2,"time_stop_bars":0,"weekend_triple_swap_exit":true},'
            '"rationale":"brief edge hypothesis"}'
        )
        limit = MAX_NEW_SETUP_PROMPT_CHARS
        if retest_style:
            example = breakout_retest.build_template(target_symbol, target_tf, retest_style)
            schema = (
                f"{catalog_txt}\nUse only the parameter names listed above, exactly as spelled. "
                "Vary the numbers and filters; do not copy the example.\nOUTPUT_JSON:\n"
                f"{json.dumps(example, separators=(',', ':'))}"
            )
            limit = MAX_FOCUS_PROMPT_CHARS
        # Only the optional history may be shortened. Cutting the end removed the schema, and the model then
        # invented parameter names that validation rejected.
        room = max(0, limit - len(head) - len(schema) - 1)
        history = f"{summary_block}{existing_line}"[:room]
        if history and not history.endswith("\n"):
            history += "\n"
        return head + history + schema

    def _deterministic_new_setup_dsl(
        self,
        *,
        target_symbol: str,
        target_tf: str,
        existing_hashes: set[str],
        attempt_index: int = 0,
    ) -> Dict[str, Any]:
        """Fallback DSL composition when `use_llm=False` (tests/offline); strictly valid causal blocks."""
        catalog = [
            {
                "name": f"{target_symbol.rstrip('#')} Inside-Bar Momentum",
                "entry_trigger": {"kind": "INSIDE_BAR_BREAKOUT", "min_mother_atr_mult": 0.8},
                "filters": [{"kind": "HTF_EMA_TREND", "ema_period": 50}],
                "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.5, "sl_buffer_atr": 0.2, "swing_lookback": 12},
                "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.8, "partial_pct_at_tp1": 50},
                "exit_profile": {"trail_mode": "ATR_CHANDELIER", "be_trigger_r": 0.8, "be_offset_r": 0.05, "chandelier_atr_mult": 2.2, "time_stop_bars": 0, "weekend_triple_swap_exit": True},
                "session_window": "ALL",
            },
            {
                "name": f"{target_symbol.rstrip('#')} Sweep Reclaim ADX",
                "entry_trigger": {"kind": "SWEEP_RECLAIM", "lookback": 18, "wick_ratio_min": 0.35},
                "filters": [{"kind": "ADX_MIN", "period": 14, "min_adx": 16.0}],
                "sl_profile": {"sl_mode": "SWING_STRUCTURE", "atr_period": 14, "atr_mult": 1.4, "sl_buffer_atr": 0.25, "swing_lookback": 12},
                "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.6, "tp2_r": 3.0, "partial_pct_at_tp1": 50},
                "exit_profile": {"trail_mode": "HWM_TIERS", "be_trigger_r": 0.7, "be_offset_r": 0.05, "chandelier_atr_mult": 2.0, "time_stop_bars": 48, "weekend_triple_swap_exit": True},
                "session_window": "LONDON",
            },
            {
                "name": f"{target_symbol.rstrip('#')} EMA Cross Volatility Breakout",
                "entry_trigger": {"kind": "EMA_CROSS", "fast_ema": 8, "slow_ema": 21},
                "filters": [{"kind": "BODY_STRENGTH", "min_body_ratio": 0.40}],
                "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.6, "sl_buffer_atr": 0.2, "swing_lookback": 12},
                "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.6, "partial_pct_at_tp1": 70},
                "exit_profile": {"trail_mode": "SWING_PIVOT", "be_trigger_r": 0.8, "be_offset_r": 0.05, "chandelier_atr_mult": 2.2, "time_stop_bars": 0, "weekend_triple_swap_exit": True},
                "session_window": "LONDON_NY_OVERLAP",
            },
            {
                "name": f"{target_symbol.rstrip('#')} RSI Mean-Revert Pullback",
                "entry_trigger": {"kind": "RSI_MEAN_REVERT", "rsi_period": 14, "oversold": 32.0, "overbought": 68.0},
                "filters": [{"kind": "ATR_REGIME", "period": 14, "min_atr_pct": 15.0, "max_atr_pct": 90.0}],
                "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.4, "sl_buffer_atr": 0.2, "swing_lookback": 12},
                "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.4, "tp2_r": 2.4, "partial_pct_at_tp1": 70},
                "exit_profile": {"trail_mode": "HWM_TIERS", "be_trigger_r": 0.65, "be_offset_r": 0.05, "chandelier_atr_mult": 2.0, "time_stop_bars": 36, "weekend_triple_swap_exit": True},
                "session_window": "ALL",
            },
        ]
        for offset in range(len(catalog)):
            cand = dict(catalog[(attempt_index + offset) % len(catalog)])
            cand["symbol"] = target_symbol.upper()
            cand["signal_tf"] = target_tf.upper() if target_tf.upper() in ("M5", "M15", "M30", "H1", "H4", "D1") else "H1"
            cand["htf_filter"] = "H4" if cand["signal_tf"] in ("M15", "M30", "H1") else "D1"
            cand["entry_type"] = "MARKET"
            cand["mode"] = "SCALP" if cand["signal_tf"] in ("M5", "M15", "M30") else "SWING"
            cand["rationale"] = f"Building-block DSL exploration for {target_symbol} {cand['signal_tf']}."
            ok, dsl_spec, lhash, _ = validate_dsl_setup_and_ast(cand)
            if ok and dsl_spec is not None and lhash not in existing_hashes:
                return cand
        cand = dict(catalog[0])
        cand["symbol"] = target_symbol.upper()
        cand["signal_tf"] = target_tf.upper() if target_tf.upper() in ("M5", "M15", "M30", "H1", "H4", "D1") else "H1"
        cand["htf_filter"] = "H4"
        cand["entry_type"] = "MARKET"
        cand["mode"] = "SCALP"
        cand["rationale"] = f"Baseline building-block DSL setup for {target_symbol}."
        return cand

    def generate_new_setup_proposal(
        self,
        db: Session,
        *,
        target_symbol: str,
        target_tf: str,
        pairs: List[str],
        setups: List[str],
        selection_reason: str,
        override_dsl_raw: Optional[Dict[str, Any]] = None,
        sample_df: Optional[pd.DataFrame] = None,
        retest_style: Optional[str] = None,
        template_only: bool = False,
    ) -> Tuple[AIStrategyProposal, Optional[AIInventedSetup]]:
        """Invent a NEW Building-Block DSL setup family, validate schema+AST+no-lookahead, dedup by logic hash.

        Tagged strictly with `source = 'LLM_NEW_SETUP'` (`created_by = 'LLM_NEW_SETUP'`).
        `retest_style` switches on the breakout-retest focus: retest entry, swing-by-swing targets, and
        the confirmation style that is part of its own logic. `template_only` builds the strategy without the AI.
        """
        context = build_research_context(db, pairs=pairs, setups=setups)
        existing_rows = db.query(AIInventedSetup).order_by(desc(AIInventedSetup.id)).all()
        existing_by_hash = {r.logic_hash: r for r in existing_rows}
        active_rules = db.query(OperatorRule).filter(OperatorRule.active == True).all()  # noqa: E712
        dont_rules = [r for r in active_rules if str(r.rule_type).upper() == "DONT"]

        raw_dsl = override_dsl_raw
        llm_model_label = "OPERATOR_DSL" if override_dsl_raw is not None else "TEMPLATE_DSL"
        source_label = "LLM_NEW_SETUP"

        if raw_dsl is None:
            pair_summary = build_pair_research_summary(db, target_symbol.upper(), limit=20, max_chars=600)
            prompt = self._build_new_setup_prompt(
                target_symbol=target_symbol,
                target_tf=target_tf,
                context=context,
                existing_setups=existing_rows,
                dont_rules=dont_rules,
                pair_summary=pair_summary,
                retest_style=retest_style,
            )
            self._last_llm_model_used = None
            llm_out = (
                None
                if template_only
                else self._call_llm(db, prompt, symbol=target_symbol, call_purpose="AI_NEW_SETUP_INVENTION")
            )
            if llm_out is not None:
                raw_dsl = llm_out
                if retest_style and isinstance(llm_out, dict):
                    raw_dsl = breakout_retest.enforce_focus(llm_out, symbol=target_symbol, timeframe=target_tf)
                llm_model_label = (
                    self._last_llm_model_used
                    or (settings.LLM_REASONING_MODEL or "gemini-3.6-flash").strip().removeprefix("models/")
                )
            elif retest_style:
                raw_dsl = breakout_retest.build_template(target_symbol, target_tf, retest_style)
                used = {
                    (str(r.name), str(r.symbol_scope).upper(), str(json.loads(r.dsl_json or "{}").get("signal_tf")).upper())
                    for r in existing_rows
                }
                for variant in range(breakout_retest.template_count(retest_style)):
                    cand = breakout_retest.build_template(target_symbol, target_tf, retest_style, variant)
                    ok_c, spec_c, _, _ = validate_dsl_setup_and_ast(cand)
                    if ok_c and spec_c is not None and (spec_c.name.strip(), target_symbol.upper(), target_tf.upper()) not in used:
                        raw_dsl = cand
                        break
                llm_model_label = "TEMPLATE_DSL"
            else:
                raw_dsl = self._deterministic_new_setup_dsl(
                    target_symbol=target_symbol,
                    target_tf=target_tf,
                    existing_hashes=set(existing_by_hash.keys()),
                    attempt_index=len(existing_rows),
                )
                llm_model_label = "TEMPLATE_DSL"

        # 1. Strict Schema + AST Validation (ZERO free code!) + per-kind param normalization
        norm = normalize_dsl_setup(raw_dsl)
        ok_dsl, dsl_spec, logic_hash, err_msg = norm.ok, norm.spec, norm.logic_hash, norm.error
        dsl_public = norm.normalized
        if not ok_dsl or dsl_spec is None:
            rej_prop = AIStrategyProposal(
                proposal_hash=hashlib.sha256(json.dumps(raw_dsl, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
                symbol=target_symbol.upper(),
                timeframe=target_tf.upper(),
                setup_type="llm_new_setup_invalid",
                strategy_id="llm_new_setup_invalid",
                spec_json=json.dumps(raw_dsl, default=str),
                rationale=f"Rejected invalid DSL setup: {err_msg}",
                selection_reason=selection_reason,
                status="REJECTED",
                filter_reason=err_msg,
                operator_review_status="REJECTED",
                created_by=source_label,
                llm_model=llm_model_label,
                created_at_utc=now_utc(),
                updated_at_utc=now_utc(),
            )
            db.add(rej_prop)
            db.commit()
            db.refresh(rej_prop)
            return rej_prop, None

        # 2. Empirical No-Lookahead Check (Causal Truncation Invariance)
        ok_causal, causal_msg = verify_dsl_no_lookahead(dsl_spec, sample_df=sample_df)
        if not ok_causal:
            rej_prop = AIStrategyProposal(
                proposal_hash=logic_hash,
                symbol=dsl_spec.symbol.upper(),
                timeframe=dsl_spec.signal_tf,
                setup_type=make_dsl_family_id(logic_hash),
                strategy_id=make_dsl_family_id(logic_hash),
                spec_json=json.dumps(dsl_public),
                rationale=dsl_spec.rationale,
                selection_reason=selection_reason,
                status="REJECTED",
                filter_reason=causal_msg,
                operator_review_status="REJECTED",
                created_by=source_label,
                llm_model=llm_model_label,
                created_at_utc=now_utc(),
                updated_at_utc=now_utc(),
            )
            db.add(rej_prop)
            db.commit()
            db.refresh(rej_prop)
            return rej_prop, None

        # The logic hash ignores market and timeframe. An idea tested on gold H1 is still untested on silver M15, so
        # another market gets its own family (its own bars, mode and results) unless the idea itself was banned.
        prior = existing_by_hash.get(logic_hash)
        if prior is not None and str(prior.status or "").upper() != "BANNED":
            prior_tf = str(json.loads(prior.dsl_json or "{}").get("signal_tf") or "").upper()
            market = (dsl_spec.symbol.strip().upper(), dsl_spec.signal_tf.upper())
            if market != (str(prior.symbol_scope or "").upper(), prior_tf):
                logic_hash = hashlib.sha256(f"{logic_hash}|{market[0]}|{market[1]}".encode("utf-8")).hexdigest()

        family_id = make_dsl_family_id(logic_hash)

        # 3. Deduplicate by canonical `logic_hash` (both AIInventedSetup AND strategy_research_log!)
        if logic_hash in existing_by_hash or is_dsl_hash_tested(db, dsl_spec.symbol.upper(), dsl_spec.signal_tf, logic_hash):
            dup_setup = existing_by_hash.get(logic_hash)
            is_banned = bool(dup_setup is not None and str(dup_setup.status or "").upper() == "BANNED")
            dup_prop = AIStrategyProposal(
                proposal_hash=logic_hash,
                symbol=dsl_spec.symbol.upper(),
                timeframe=dsl_spec.signal_tf,
                setup_type=dup_setup.family_id if dup_setup else family_id,
                strategy_id=dup_setup.family_id if dup_setup else family_id,
                spec_json=json.dumps(dsl_public),
                rationale=dsl_spec.rationale,
                selection_reason=selection_reason,
                status="FILTERED_BY_RULE" if is_banned else "DEDUPED",
                filter_reason=(
                    f"BANNED_SETUP_FAMILY: Logic matches banned family '{dup_setup.name}' ({dup_setup.family_id})."
                    if is_banned and dup_setup is not None
                    else (
                        f"DSL_LOGIC_DUPLICATE: Identical logic hash already exists as '{dup_setup.name}' ({dup_setup.family_id})."
                        if dup_setup is not None
                        else f"DSL_HASH_ALREADY_TESTED: {logic_hash[:12]} already logged in strategy_research_log."
                    )
                ),
                operator_review_status="REJECTED",
                created_by=source_label,
                llm_model=llm_model_label,
                created_at_utc=now_utc(),
                updated_at_utc=now_utc(),
            )
            db.add(dup_prop)
            db.commit()
            db.refresh(dup_prop)
            return dup_prop, dup_setup

        # 4. Persist NEW validated setup family & register compiled DSLStrategyAdapter
        plain_english = describe_dsl_plain_english(dsl_spec)
        inv_setup = AIInventedSetup(
            family_id=family_id,
            logic_hash=logic_hash,
            name=dsl_spec.name.strip(),
            symbol_scope=dsl_spec.symbol.strip().upper(),
            asset_class=infer_symbol_asset_class(dsl_spec.symbol),
            dsl_json=json.dumps(dsl_public, sort_keys=True),
            plain_english_logic=plain_english,
            rationale=dsl_spec.rationale,
            llm_model=llm_model_label,
            source="LLM_NEW_SETUP",
            status="ACTIVE",
            created_at_utc=now_utc(),
            updated_at_utc=now_utc(),
        )
        db.add(inv_setup)
        db.flush()

        adapter = DSLStrategyAdapter(dsl_spec, logic_hash=logic_hash)
        register_dynamic_strategy(adapter)

        combo_spec = _dsl_spec_to_combination_spec(dsl_spec, family_id)

        # 5. Pre-test operator DONT rule filter (ZERO trials consumed if blocked!)
        blocked, block_reason, _ = evaluate_operator_dont_rules(
            combo_spec, dont_rules, effective_sessions=dsl_effective_sessions(dsl_spec)
        )
        prop_status = "FILTERED_BY_RULE" if blocked else "PROPOSED"
        prop_filter = block_reason if blocked else None

        proposal = AIStrategyProposal(
            proposal_hash=combo_spec.combo_hash,
            symbol=combo_spec.symbol,
            timeframe=combo_spec.signal_tf,
            setup_type=family_id,
            strategy_id=family_id,
            spec_json=combo_spec.canonical_json(),
            rationale=f"[NEW SETUP: {dsl_spec.name}] {dsl_spec.rationale} | {plain_english}",
            selection_reason=selection_reason,
            context_snapshot_json=json.dumps(
                {
                    "invented_setup_id": inv_setup.id,
                    "family_id": family_id,
                    "logic_hash": logic_hash,
                    "retest_style": retest_style,
                    "dsl_normalization_warnings": list(norm.warnings),
                }
            ),
            status=prop_status,
            filter_reason=prop_filter,
            operator_review_status="PENDING",
            created_by=source_label,
            llm_model=llm_model_label,
            created_at_utc=now_utc(),
            updated_at_utc=now_utc(),
        )
        db.add(proposal)
        db.commit()
        db.refresh(inv_setup)
        db.refresh(proposal)
        return proposal, inv_setup


def hydrate_invented_setup_adapter(db: Session, family_id: str) -> Optional[DSLStrategyAdapter]:
    """Load an AI-invented DSL setup from DB, validate schema+AST, and register in STRATEGY_REGISTRY."""
    row = db.query(AIInventedSetup).filter(AIInventedSetup.family_id == family_id).first()
    if row is None:
        return None
    try:
        raw = json.loads(row.dsl_json or "{}")
    except Exception:
        return None
    # legacy=True: stored families always load (session conflicts downgraded to warnings)
    ok, dsl_spec, lhash, _ = validate_dsl_setup_and_ast(raw, legacy=True)
    if not ok or dsl_spec is None:
        return None
    adapter = DSLStrategyAdapter(dsl_spec, logic_hash=row.logic_hash or lhash)
    register_dynamic_strategy(adapter)
    return adapter


def hydrate_all_active_invented_setups(db: Session) -> List[DSLStrategyAdapter]:
    """Register all non-banned AI-invented DSL setup families into STRATEGY_REGISTRY."""
    rows = db.query(AIInventedSetup).filter(AIInventedSetup.status.in_(["ACTIVE", "KEPT"])).all()
    adapters: List[DSLStrategyAdapter] = []
    for row in rows:
        try:
            raw = json.loads(row.dsl_json or "{}")
            ok, dsl_spec, lhash, _ = validate_dsl_setup_and_ast(raw, legacy=True)
            if ok and dsl_spec is not None:
                ad = DSLStrategyAdapter(dsl_spec, logic_hash=row.logic_hash or lhash)
                register_dynamic_strategy(ad)
                adapters.append(ad)
        except Exception:
            continue
    return adapters


def _dsl_spec_to_combination_spec(dsl_spec: SetupDSLSpec, family_id: str) -> CombinationSpec:
    """Map a validated SetupDSLSpec onto the canonical Phase 4 `CombinationSpec`."""
    sl = dsl_spec.sl_profile
    tp = dsl_spec.tp_profile
    ex = dsl_spec.exit_profile
    return CombinationSpec(
        strategy_id=family_id,
        strategy_params={
            "atr_sl_mult": float(sl.atr_mult),
            "lookback_scale": 1.0,
            "entry_type": dsl_spec.entry_type,
        },
        symbol=dsl_spec.symbol.strip().upper(),
        signal_tf=dsl_spec.signal_tf,
        trigger_tf=dsl_spec.signal_tf,
        htf_filter=dsl_spec.htf_filter,
        session_window=dsl_spec.session_window,
        days_of_week=[0, 1, 2, 3, 4],
        news_filter={"enabled": True, "minutes": 15},
        entry_rule={
            "entry_type": dsl_spec.entry_type,
            "trigger_tf": dsl_spec.signal_tf,
            "max_entry_drift_atr": 0.15,
            "limit_ttl_bars": 12,
        },
        sl_rule={
            "sl_mode": "FIXED_R_FROM_INVALIDATION",
            "atr_tf": dsl_spec.signal_tf,
            "atr_mult": float(sl.atr_mult),
            "sl_buffer_atr": 0.0,
        },
        tp_rule={
            "tp_mode": (tp.tp_mode if tp.tp_mode in ("SWING_TARGET", "SWING_LADDER") else "STRATEGY"),
            "tp1_r": float(tp.tp1_r),
            "tp2_r": float(tp.tp2_r),
            "partial_pct_at_tp1": int(tp.partial_pct_at_tp1),
            # SWING_TARGET-only keys (omitted otherwise so combo hashes stay clean)
            **(
                {"swing_target_lookback": int(tp.swing_target_lookback), "swing_tf": dsl_spec.signal_tf}
                if tp.tp_mode == "SWING_TARGET"
                else {}
            ),
            **(
                {
                    "ladder_max_targets": int(tp.ladder_max_targets),
                    "ladder_lookback": int(tp.ladder_lookback),
                    "ladder_min_gap_r": float(tp.ladder_min_gap_r),
                    "swing_tf": dsl_spec.signal_tf,
                }
                if tp.tp_mode == "SWING_LADDER"
                else {}
            ),
        },
        exit_profile={
            "trail_mode": ex.trail_mode,
            "be_trigger_r": float(ex.be_trigger_r),
            "be_offset_r": float(ex.be_offset_r),
            "partial_pct_at_tp1": int(tp.partial_pct_at_tp1),
            "chandelier_atr_mult": float(ex.chandelier_atr_mult),
            "time_stop_bars": int(ex.time_stop_bars),
            "weekend_triple_swap_exit": False,
        },
        regime_filter={"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0},
    )


def compute_model_pass_rates(db: Session) -> List[Dict[str, Any]]:
    """Aggregate proposal count, tested count, passed count, and pass rate (%) grouped by `llm_model`."""
    props = db.query(AIStrategyProposal).order_by(desc(AIStrategyProposal.id)).all()
    combo_ids = sorted({int(p.combination_id) for p in props if p.combination_id})
    lc_map: Dict[int, str] = {}
    if combo_ids:
        for lc in (
            db.query(CombinationLifecycle)
            .filter(CombinationLifecycle.combination_id.in_(combo_ids))
            .order_by(desc(CombinationLifecycle.id))
            .all()
        ):
            if lc.combination_id not in lc_map:
                lc_map[lc.combination_id] = str(lc.status or "").upper()

    buckets: Dict[str, Dict[str, Any]] = {}
    for p in props:
        model_name = (p.llm_model or "").strip()
        if not model_name:
            cb = str(p.created_by or "").upper()
            if cb == "SYSTEM_DATA_GATE":
                model_name = "DATA_GATE"
            elif cb == "OPERATOR":
                model_name = "OPERATOR"
            elif cb == "LLM":
                model_name = "LLM (legacy)"
            else:
                model_name = "TEMPLATE"

        b = buckets.setdefault(
            model_name,
            {
                "llm_model": model_name,
                "total_proposals": 0,
                "tested_count": 0,
                "passed_count": 0,
                "rejected_count": 0,
                "skipped_count": 0,
                "pass_rate_pct": 0.0,
            },
        )
        b["total_proposals"] += 1
        if p.status == "TESTED":
            b["tested_count"] += 1
            lc_st = lc_map.get(p.combination_id, "REJECTED") if p.combination_id else "REJECTED"
            if lc_st in ("BACKTEST_PASSED", "VALIDATED", "SHADOW", "DEMO", "LIVE_SMALL", "LIVE"):
                b["passed_count"] += 1
            else:
                b["rejected_count"] += 1
        elif p.status in ("FILTERED_BY_RULE", "DEDUPED", "INSUFFICIENT_HISTORY", "BLOCKED_NO_DATA", "DQ_BLOCKED", "LLM_ERROR"):
            b["skipped_count"] += 1

    out = list(buckets.values())
    for row in out:
        row["pass_rate_pct"] = (
            round((row["passed_count"] / row["tested_count"]) * 100.0, 1)
            if row["tested_count"] > 0
            else 0.0
        )
    out.sort(key=lambda r: (r["tested_count"], r["total_proposals"]), reverse=True)
    return out


strategy_generator = StrategyGenerator()
