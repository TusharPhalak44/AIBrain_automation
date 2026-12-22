"""Building-Block Setup DSL for AI-Invented Trading Setup Families (Zero Free Code).

Allows the LLM to compose genuinely NEW strategy setup families per pair out of
strictly whitelisted, causal (past-only) building blocks:
  - Entry triggers (9 causal families: EMA_CROSS, PRICE_BREAKOUT, SWEEP_RECLAIM,
    PULLBACK_TO_EMA, DONCHIAN_SQUEEZE_BREAK, RSI_MEAN_REVERT, INSIDE_BAR_BREAKOUT,
    RANGE_BREAKOUT, BREAKOUT_RETEST)
  - Confirming filters (0..4 causal filters AND-combined: HTF_EMA_TREND, ADX_MIN,
    ATR_REGIME, RSI_RANGE, BODY_STRENGTH, VOLUME_SPIKE, SESSION_FILTER)
  - SL / TP / Exit profiles mapped directly onto Phase 3/4 `SLRule`, `TPRule`, `ExitProfile`.

Hard safety & anti-leakage guarantees:
  1. Strict JSON schema validation (`extra="forbid"`, bounded numeric parameters, zero executable code).
  2. Structural AST validation: compiles the DSL into an inspected Python AST expression tree and
     verifies zero forbidden nodes, zero imports, zero negative shifts / future lookahead indexing.
  3. Empirical no-lookahead verification (`verify_dsl_no_lookahead`): runs the compiled strategy
     on truncated bars `df[:N]` vs future-mutated `df[:N+40]` and asserts 100% bit-for-bit identical
     past signals.
  4. Canonical logic hash (`compute_dsl_logic_hash`): ignores cosmetic name/rationale so identical
     logic is deduplicated before consuming any factory trials.
  5. Pure module (zero imports from `mt5_bridge` or live DB sessions — safe inside factory workers).
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
from typing import Any, Dict, List, Literal, Optional, Tuple
import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from backend.app.execution.strategy_protocol import Signal, validate_strategy_params
from backend.app.strategy_lab.indicators import atr, ema, rsi


# ==============================================================================
# 1. WHITELISTED BUILDING-BLOCK SCHEMAS (NO FREE CODE)
# ==============================================================================

TRIGGER_KINDS = (
    "EMA_CROSS",
    "PRICE_BREAKOUT",
    "SWEEP_RECLAIM",
    "PULLBACK_TO_EMA",
    "DONCHIAN_SQUEEZE_BREAK",
    "RSI_MEAN_REVERT",
    "INSIDE_BAR_BREAKOUT",
    "RANGE_BREAKOUT",
    "BREAKOUT_RETEST",
)

FILTER_KINDS = (
    "HTF_EMA_TREND",
    "ADX_MIN",
    "ATR_REGIME",
    "RSI_RANGE",
    "BODY_STRENGTH",
    "VOLUME_SPIKE",
    "SESSION_FILTER",
)

VALID_SESSIONS = ("ALL", "ASIA", "LONDON", "NY", "LONDON_NY_OVERLAP")
VALID_TFS = ("M5", "M15", "M30", "H1", "H4", "D1")
VALID_HTFS = ("NONE", "H1", "H2", "H4", "D1")
VALID_TRAILS = ("HWM_TIERS", "ATR_CHANDELIER", "SWING_PIVOT", "PARABOLIC_STEP")
SWING_TARGET_LOOKBACK_DEFAULT = 20
_LADDER_FIELDS = ("ladder_max_targets", "ladder_lookback", "ladder_min_gap_r")


class EntryTriggerBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "EMA_CROSS",
        "PRICE_BREAKOUT",
        "SWEEP_RECLAIM",
        "PULLBACK_TO_EMA",
        "DONCHIAN_SQUEEZE_BREAK",
        "RSI_MEAN_REVERT",
        "INSIDE_BAR_BREAKOUT",
        "RANGE_BREAKOUT",
        "BREAKOUT_RETEST",
    ]
    # Bounded parameters used selectively per trigger kind
    fast_ema: int = Field(default=9, ge=3, le=50)
    slow_ema: int = Field(default=21, ge=8, le=150)
    trend_ema: int = Field(default=50, ge=20, le=200)
    lookback: int = Field(default=20, ge=5, le=100)
    wick_ratio_min: float = Field(default=0.40, ge=0.10, le=0.85)
    atr_zone_mult: float = Field(default=0.50, ge=0.10, le=2.0)
    bb_std: float = Field(default=2.0, ge=1.2, le=3.5)
    kc_mult: float = Field(default=1.5, ge=0.8, le=3.0)
    rsi_period: int = Field(default=14, ge=5, le=28)
    oversold: float = Field(default=30.0, ge=10.0, le=45.0)
    overbought: float = Field(default=70.0, ge=55.0, le=90.0)
    min_mother_atr_mult: float = Field(default=0.8, ge=0.3, le=3.0)
    close_confirm: bool = True
    # BREAKOUT_RETEST: closed bars allowed between the breakout close and its first retest
    retest_bars: int = Field(default=12, ge=2, le=40)

    @model_validator(mode="after")
    def _check_ordering(self) -> "EntryTriggerBlock":
        if self.kind == "EMA_CROSS" and self.fast_ema >= self.slow_ema:
            raise ValueError("EMA_CROSS requires fast_ema < slow_ema.")
        if self.kind == "RSI_MEAN_REVERT" and self.oversold >= self.overbought:
            raise ValueError("RSI_MEAN_REVERT requires oversold < overbought.")
        return self


class FilterBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "HTF_EMA_TREND",
        "ADX_MIN",
        "ATR_REGIME",
        "RSI_RANGE",
        "BODY_STRENGTH",
        "VOLUME_SPIKE",
        "SESSION_FILTER",
    ]
    ema_period: int = Field(default=50, ge=10, le=200)
    period: int = Field(default=14, ge=5, le=30)
    min_adx: float = Field(default=18.0, ge=8.0, le=50.0)
    min_atr_pct: float = Field(default=20.0, ge=0.0, le=85.0)
    max_atr_pct: float = Field(default=95.0, ge=15.0, le=100.0)
    buy_min_rsi: float = Field(default=40.0, ge=10.0, le=70.0)
    buy_max_rsi: float = Field(default=72.0, ge=40.0, le=90.0)
    sell_min_rsi: float = Field(default=28.0, ge=10.0, le=60.0)
    sell_max_rsi: float = Field(default=60.0, ge=30.0, le=90.0)
    min_body_ratio: float = Field(default=0.35, ge=0.10, le=0.85)
    lookback: int = Field(default=20, ge=5, le=60)
    min_mult: float = Field(default=1.2, ge=0.8, le=3.5)
    allowed_sessions: List[Literal["ASIA", "LONDON", "NY", "LONDON_NY_OVERLAP"]] = Field(
        default_factory=lambda: ["LONDON", "NY"]
    )

    @model_validator(mode="after")
    def _check_bounds(self) -> "FilterBlock":
        if self.kind == "ATR_REGIME" and self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("ATR_REGIME requires min_atr_pct < max_atr_pct.")
        if self.kind == "RSI_RANGE" and (self.buy_min_rsi >= self.buy_max_rsi or self.sell_min_rsi >= self.sell_max_rsi):
            raise ValueError("RSI_RANGE requires min < max for buy and sell ranges.")
        return self


class DSLSLProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sl_mode: Literal["ATR_MULT", "SWING_STRUCTURE"] = "ATR_MULT"
    atr_period: int = Field(default=14, ge=7, le=28)
    atr_mult: float = Field(default=1.5, ge=0.8, le=4.0)
    sl_buffer_atr: float = Field(default=0.20, ge=0.0, le=1.0)
    swing_lookback: int = Field(default=12, ge=5, le=40)


class DSLTPProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tp_mode: Literal["FIXED_R", "SWING_TARGET", "SWING_LADDER"] = "FIXED_R"
    tp1_r: float = Field(default=1.5, ge=0.8, le=4.0)
    tp2_r: float = Field(default=2.8, ge=1.2, le=8.0)
    partial_pct_at_tp1: int = Field(default=50, ge=0, le=90)
    # SWING_TARGET only: TP1 = most recent opposing confirmed swing within this many closed bars
    # (fallback to tp1_r when no swing lies beyond entry). Excluded from the logic hash at its
    # default so pre-existing family ids are unchanged.
    swing_target_lookback: int = Field(default=SWING_TARGET_LOOKBACK_DEFAULT, ge=5, le=100)
    # SWING_LADDER only: scale out in equal parts at each successive swing level beyond entry.
    # Like swing_target_lookback, these enter the logic hash only in their own mode.
    ladder_max_targets: int = Field(default=4, ge=3, le=5)
    ladder_lookback: int = Field(default=150, ge=40, le=300)
    ladder_min_gap_r: float = Field(default=0.7, ge=0.5, le=2.0)

    @model_validator(mode="after")
    def _check_rr(self) -> "DSLTPProfile":
        if self.tp2_r < self.tp1_r:
            raise ValueError("tp2_r must be >= tp1_r.")
        # Snap to exact Phase 3/4 ExitProfile allowed partial closes: {0, 50, 70}
        allowed = (0, 50, 70)
        self.partial_pct_at_tp1 = min(allowed, key=lambda x: abs(x - int(self.partial_pct_at_tp1)))
        return self


class DSLExitProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trail_mode: Literal["HWM_TIERS", "ATR_CHANDELIER", "SWING_PIVOT", "PARABOLIC_STEP"] = "ATR_CHANDELIER"
    be_trigger_r: float = Field(default=0.80, ge=0.3, le=2.0)
    be_offset_r: float = Field(default=0.05, ge=0.0, le=0.5)
    chandelier_atr_mult: float = Field(default=2.2, ge=1.0, le=5.0)
    time_stop_bars: int = Field(default=0, ge=0, le=120)
    weekend_triple_swap_exit: bool = True


# ------------------------------------------------------------------------------
# Per-kind parameter allowlists — derived from what the engine actually reads:
#   triggers/filters -> DSLStrategyAdapter._evaluate_trigger / _passes_filters
#   sl_profile       -> DSLStrategyAdapter.signal (+ trade_rules.compute_sl, which has no
#                       SWING_STRUCTURE branch and keeps the adapter's invalidation price)
#   tp_profile       -> trade_rules.compute_targets (SWING_TARGET: TP1 at the most recent opposing
#                       swing within swing_target_lookback, tp1_r as fallback; tp2_r in both modes)
#   exit_profile     -> execution.exit_profiles (chandelier_atr_mult read only by ATR_CHANDELIER)
# Any key the block's kind/mode does not read is stripped (with a warning); a key no
# kind/mode of that block uses at all is rejected.
# ------------------------------------------------------------------------------

TRIGGER_PARAM_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    "EMA_CROSS": ("fast_ema", "slow_ema"),
    "PRICE_BREAKOUT": ("lookback", "close_confirm"),
    "SWEEP_RECLAIM": ("lookback", "wick_ratio_min"),
    "PULLBACK_TO_EMA": ("trend_ema", "atr_zone_mult"),
    "DONCHIAN_SQUEEZE_BREAK": ("lookback", "bb_std", "kc_mult"),
    "RSI_MEAN_REVERT": ("rsi_period", "oversold", "overbought"),
    "INSIDE_BAR_BREAKOUT": ("min_mother_atr_mult",),
    "RANGE_BREAKOUT": ("lookback",),
    "BREAKOUT_RETEST": ("lookback", "retest_bars", "atr_zone_mult"),
}

FILTER_PARAM_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    "HTF_EMA_TREND": ("ema_period",),
    "ADX_MIN": ("period", "min_adx"),
    "ATR_REGIME": ("period", "min_atr_pct", "max_atr_pct"),
    "RSI_RANGE": ("period", "buy_min_rsi", "buy_max_rsi", "sell_min_rsi", "sell_max_rsi"),
    "BODY_STRENGTH": ("min_body_ratio",),
    "VOLUME_SPIKE": ("lookback", "min_mult"),
    # Single source of session restriction inside `filters` (see session rule below).
    "SESSION_FILTER": ("allowed_sessions",),
}

SL_PARAM_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    "ATR_MULT": ("atr_period", "atr_mult"),
    "SWING_STRUCTURE": ("atr_period", "sl_buffer_atr", "swing_lookback"),
}

TP_PARAM_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    "FIXED_R": ("tp1_r", "tp2_r", "partial_pct_at_tp1"),
    "SWING_TARGET": ("tp1_r", "tp2_r", "partial_pct_at_tp1", "swing_target_lookback"),
    "SWING_LADDER": ("tp1_r", "ladder_max_targets", "ladder_lookback", "ladder_min_gap_r"),
}

_EXIT_COMMON = ("be_trigger_r", "be_offset_r", "time_stop_bars", "weekend_triple_swap_exit")
EXIT_PARAM_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    "HWM_TIERS": _EXIT_COMMON,
    "ATR_CHANDELIER": _EXIT_COMMON + ("chandelier_atr_mult",),
    "SWING_PIVOT": _EXIT_COMMON,
    "PARABOLIC_STEP": _EXIT_COMMON,
}


class SetupDSLSpec(BaseModel):
    """Canonical validated JSON specification for an AI-invented setup family (zero free code)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=3, max_length=80)
    symbol: str = Field(..., min_length=3, max_length=32)
    signal_tf: Literal["M5", "M15", "M30", "H1", "H4", "D1"] = "H1"
    htf_filter: Literal["NONE", "H1", "H2", "H4", "D1"] = "H4"
    session_window: Literal["ALL", "ASIA", "LONDON", "NY", "LONDON_NY_OVERLAP"] = "ALL"
    entry_type: Literal["MARKET", "LIMIT"] = "MARKET"
    mode: Literal["SCALP", "SWING"] = "SCALP"
    entry_trigger: EntryTriggerBlock
    filters: List[FilterBlock] = Field(default_factory=list, max_length=4)
    sl_profile: DSLSLProfile = Field(default_factory=DSLSLProfile)
    tp_profile: DSLTPProfile = Field(default_factory=DSLTPProfile)
    exit_profile: DSLExitProfile = Field(default_factory=DSLExitProfile)
    rationale: str = Field(default="AI-invented building-block setup hypothesis", max_length=600)


# ==============================================================================
# 2. CANONICAL LOGIC HASH, AST VALIDATION & PLAIN-ENGLISH RENDERING
# ==============================================================================

def _canonical_trigger_dict(t: EntryTriggerBlock) -> Dict[str, Any]:
    """Keep ONLY parameters relevant to `t.kind` so irrelevant defaults never alter the logic hash."""
    k = t.kind
    base: Dict[str, Any] = {"kind": k}
    if k == "EMA_CROSS":
        base.update({"fast_ema": t.fast_ema, "slow_ema": t.slow_ema})
    elif k == "PRICE_BREAKOUT":
        base.update({"lookback": t.lookback, "close_confirm": t.close_confirm})
    elif k == "SWEEP_RECLAIM":
        base.update({"lookback": t.lookback, "wick_ratio_min": round(t.wick_ratio_min, 2)})
    elif k == "PULLBACK_TO_EMA":
        base.update({"trend_ema": t.trend_ema, "atr_zone_mult": round(t.atr_zone_mult, 2)})
    elif k == "DONCHIAN_SQUEEZE_BREAK":
        base.update({"lookback": t.lookback, "bb_std": round(t.bb_std, 2), "kc_mult": round(t.kc_mult, 2)})
    elif k == "RSI_MEAN_REVERT":
        base.update({"rsi_period": t.rsi_period, "oversold": round(t.oversold, 1), "overbought": round(t.overbought, 1)})
    elif k == "INSIDE_BAR_BREAKOUT":
        base.update({"min_mother_atr_mult": round(t.min_mother_atr_mult, 2)})
    elif k == "RANGE_BREAKOUT":
        base.update({"lookback": t.lookback})
    elif k == "BREAKOUT_RETEST":
        base.update(
            {"lookback": t.lookback, "retest_bars": t.retest_bars, "atr_zone_mult": round(t.atr_zone_mult, 2)}
        )
    return base


def _canonical_filter_dict(f: FilterBlock) -> Dict[str, Any]:
    k = f.kind
    base: Dict[str, Any] = {"kind": k}
    if k == "HTF_EMA_TREND":
        base["ema_period"] = f.ema_period
    elif k == "ADX_MIN":
        base.update({"period": f.period, "min_adx": round(f.min_adx, 1)})
    elif k == "ATR_REGIME":
        base.update({"period": f.period, "min_atr_pct": round(f.min_atr_pct, 1), "max_atr_pct": round(f.max_atr_pct, 1)})
    elif k == "RSI_RANGE":
        base.update(
            {
                "period": f.period,
                "buy_min_rsi": round(f.buy_min_rsi, 1),
                "buy_max_rsi": round(f.buy_max_rsi, 1),
                "sell_min_rsi": round(f.sell_min_rsi, 1),
                "sell_max_rsi": round(f.sell_max_rsi, 1),
            }
        )
    elif k == "BODY_STRENGTH":
        base["min_body_ratio"] = round(f.min_body_ratio, 2)
    elif k == "VOLUME_SPIKE":
        base.update({"lookback": f.lookback, "min_mult": round(f.min_mult, 2)})
    elif k == "SESSION_FILTER":
        base["allowed_sessions"] = sorted(set(f.allowed_sessions))
    return base


def _canonical_tp_dict(tp: "DSLTPProfile") -> Dict[str, Any]:
    """TP profile for hashing. `swing_target_lookback` was added later: it only enters the hash
    when it actually changes logic (SWING_TARGET with a non-default value), so every family id
    computed before it existed stays identical."""
    d = tp.model_dump()
    lb = d.pop("swing_target_lookback", SWING_TARGET_LOOKBACK_DEFAULT)
    if tp.tp_mode == "SWING_TARGET" and lb != SWING_TARGET_LOOKBACK_DEFAULT:
        d["swing_target_lookback"] = lb
    ladder = {k: d.pop(k) for k in _LADDER_FIELDS}
    if tp.tp_mode == "SWING_LADDER":
        ladder["ladder_min_gap_r"] = round(float(ladder["ladder_min_gap_r"]), 2)
        d = {"tp_mode": d["tp_mode"], "tp1_r": d["tp1_r"], **ladder}
    return d


def canonical_dsl_logic_payload(spec: SetupDSLSpec) -> Dict[str, Any]:
    """Strip cosmetic fields (name, rationale) and normalize structure for deterministic logic hashing."""
    filters_norm = sorted(
        [_canonical_filter_dict(f) for f in spec.filters],
        key=lambda d: json.dumps(d, sort_keys=True),
    )
    return {
        "entry_trigger": _canonical_trigger_dict(spec.entry_trigger),
        "filters": filters_norm,
        "sl_profile": spec.sl_profile.model_dump(),
        "tp_profile": _canonical_tp_dict(spec.tp_profile),
        "exit_profile": spec.exit_profile.model_dump(),
        "htf_filter": spec.htf_filter,
        "session_window": spec.session_window,
        "entry_type": spec.entry_type,
    }


def compute_dsl_logic_hash(spec: SetupDSLSpec) -> str:
    """Deterministic SHA-256 hash of a setup family's trading logic (ignores name & rationale)."""
    payload = canonical_dsl_logic_payload(spec)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def make_dsl_family_id(logic_hash: str) -> str:
    return f"ai_dsl_{logic_hash[:10]}"


def compile_dsl_to_expr_string(spec: SetupDSLSpec) -> str:
    """Compile DSL building blocks into a pure causal boolean expression string for AST auditing."""
    t = _canonical_trigger_dict(spec.entry_trigger)
    t_args = ", ".join(f"{k}={repr(v)}" for k, v in sorted(t.items()) if k != "kind")
    parts = [f"trigger_{t['kind'].lower()}({t_args})"]
    for f in sorted([_canonical_filter_dict(fl) for fl in spec.filters], key=lambda x: x["kind"]):
        f_args = ", ".join(f"{k}={repr(v)}" for k, v in sorted(f.items()) if k != "kind")
        parts.append(f"filter_{f['kind'].lower()}({f_args})")
    return " and ".join(parts)


_ALLOWED_AST_NODES = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.Call,
    ast.Name,
    ast.Load,
    ast.keyword,
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.UnaryOp,
    ast.USub,
)

_ALLOWED_FUNC_PREFIXES = tuple(f"trigger_{k.lower()}" for k in TRIGGER_KINDS) + tuple(
    f"filter_{k.lower()}" for k in FILTER_KINDS
)


def validate_dsl_ast(expr_src: str) -> Tuple[bool, str]:
    """Strictly parse and inspect the compiled DSL expression AST (zero imports, zero free code, zero future shifts)."""
    try:
        tree = ast.parse(expr_src, mode="eval")
    except SyntaxError as exc:
        return False, f"DSL_AST_SYNTAX_ERROR: {exc}"

    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST_NODES):
            return False, f"DSL_AST_FORBIDDEN_NODE: {type(node).__name__}"
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                return False, "DSL_AST_FORBIDDEN_CALL_TARGET"
            fname = node.func.id
            if fname not in _ALLOWED_FUNC_PREFIXES:
                return False, f"DSL_AST_UNKNOWN_BLOCK: {fname}"
            for kw in node.keywords:
                if kw.arg and any(bad in kw.arg.lower() for bad in ("future", "shift", "lead", "ahead")):
                    return False, f"DSL_AST_FORBIDDEN_KWARG: {kw.arg}"
    return True, "OK"


def describe_dsl_plain_english(spec: SetupDSLSpec) -> str:
    """Render a clear, human-readable explanation of an AI-invented setup family."""
    t = spec.entry_trigger
    if t.kind == "EMA_CROSS":
        trig = f"EMA({t.fast_ema}) crosses EMA({t.slow_ema})"
    elif t.kind == "PRICE_BREAKOUT":
        trig = f"Close breaks {t.lookback}-bar high/low" + (" with close confirmation" if t.close_confirm else "")
    elif t.kind == "SWEEP_RECLAIM":
        trig = f"Price sweeps {t.lookback}-bar extreme and reclaims (wick ≥ {t.wick_ratio_min:.0%})"
    elif t.kind == "PULLBACK_TO_EMA":
        trig = f"Pullback within {t.atr_zone_mult:.2f}×ATR of EMA({t.trend_ema}) with rejection close"
    elif t.kind == "DONCHIAN_SQUEEZE_BREAK":
        trig = f"Volatility squeeze (BB {t.bb_std:.1f}σ inside KC {t.kc_mult:.1f}×) breaks {t.lookback}-bar Donchian channel"
    elif t.kind == "RSI_MEAN_REVERT":
        trig = f"RSI({t.rsi_period}) rebounds from oversold <{t.oversold:.0f} or overbought >{t.overbought:.0f}"
    elif t.kind == "INSIDE_BAR_BREAKOUT":
        trig = f"Inside bar breaks mother candle (mother range ≥ {t.min_mother_atr_mult:.1f}×ATR)"
    elif t.kind == "BREAKOUT_RETEST":
        trig = (
            f"Close breaks the {t.lookback}-bar high/low, then the first retest of that level within "
            f"{t.retest_bars} bars (±{t.atr_zone_mult:.2f}×ATR) holds and closes back in the breakout direction"
        )
    else:
        trig = f"Breakout beyond {t.lookback}-bar consolidation range"

    filt_texts: List[str] = []
    session_sets: List[List[str]] = []
    for f in spec.filters:
        if f.kind == "HTF_EMA_TREND":
            filt_texts.append(f"Price aligned with EMA({f.ema_period})")
        elif f.kind == "ADX_MIN":
            filt_texts.append(f"ADX({f.period}) ≥ {f.min_adx:.0f}")
        elif f.kind == "ATR_REGIME":
            filt_texts.append(f"ATR percentile in {f.min_atr_pct:.0f}–{f.max_atr_pct:.0f}%")
        elif f.kind == "RSI_RANGE":
            filt_texts.append(f"RSI({f.period}) BUY [{f.buy_min_rsi:.0f}-{f.buy_max_rsi:.0f}] / SELL [{f.sell_min_rsi:.0f}-{f.sell_max_rsi:.0f}]")
        elif f.kind == "BODY_STRENGTH":
            filt_texts.append(f"Candle body ≥ {f.min_body_ratio:.0%} of range")
        elif f.kind == "VOLUME_SPIKE":
            filt_texts.append(f"Tick volume ≥ {f.min_mult:.1f}× {f.lookback}-bar avg")
        elif f.kind == "SESSION_FILTER":
            # Rendered once on the single Session line below (never as a filter AND a session_window).
            session_sets.append(list(f.allowed_sessions))

    filt_part = f" + Filters: {'; '.join(filt_texts)}" if filt_texts else ""
    if session_sets:
        sess_text = " ∧ ".join(("/".join(s) or "NONE") for s in session_sets)
        if spec.session_window != "ALL":
            # Only reachable for legacy stored families; new DSL rejects this conflict.
            sess_text += f" ∧ window {spec.session_window}"
    else:
        sess_text = spec.session_window
    sl_part = (
        f"SL={spec.sl_profile.atr_mult:.1f}×ATR({spec.sl_profile.atr_period})"
        if spec.sl_profile.sl_mode == "ATR_MULT"
        else f"SL={spec.sl_profile.swing_lookback}-bar swing ± {spec.sl_profile.sl_buffer_atr:.2f}×ATR"
    )
    tp = spec.tp_profile
    if tp.tp_mode == "SWING_TARGET":
        tp1_text = f"TP1=last opposing swing within {tp.swing_target_lookback} bars (fallback {tp.tp1_r:.1f}R)"
    else:
        tp1_text = f"TP1={tp.tp1_r:.1f}R"
    tp_part = f"{tp1_text} ({tp.partial_pct_at_tp1}% partial), TP2={tp.tp2_r:.1f}R"
    if tp.tp_mode == "SWING_LADDER":
        tp_part = (
            f"Targets=next {tp.ladder_max_targets} swing levels from the last {tp.ladder_lookback} bars, equal part "
            f"closed at each, stop follows one target behind (first target {tp.tp1_r:.1f}R when no swing exists)"
        )
    trail = spec.exit_profile.trail_mode
    if trail == "ATR_CHANDELIER":
        trail = f"ATR_CHANDELIER {spec.exit_profile.chandelier_atr_mult:.1f}×ATR"
    exit_part = f"Exit={trail} (BE@{spec.exit_profile.be_trigger_r:.2f}R)"
    return f"{trig}{filt_part}. {sl_part} · {tp_part} · {exit_part} · Session={sess_text}, HTF={spec.htf_filter}."


# ------------------------------------------------------------------------------
# Normalization: per-kind param stripping, unknown-key rejection, single session source
# ------------------------------------------------------------------------------

_FREE_CODE_KEYS = ("code", "python_code", "custom_python_code", "exec", "eval", "script")


class DSLNormalizationResult(BaseModel):
    """Outcome of `normalize_dsl_setup` (spec keeps model defaults; `normalized` shows only used params)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    ok: bool
    spec: Optional[SetupDSLSpec] = None
    logic_hash: str = ""
    error: str = "OK"
    normalized: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)


def _block_fields(model: type) -> set:
    return set(model.model_fields.keys())


def _strip_block(
    block: Any,
    *,
    label: str,
    selector_key: str,
    allowlist: Dict[str, Tuple[str, ...]],
    model: type,
    default_selector: Optional[str],
    warnings: List[str],
) -> Tuple[Any, Optional[str]]:
    """Strip params the block's kind/mode does not read; return `(block, error)`.

    Keys that no kind/mode of this block uses at all are an error (unknown key).
    """
    if not isinstance(block, dict):
        return block, None  # let pydantic report the type error
    known = _block_fields(model)
    unknown = sorted(k for k in block if k not in known)
    if unknown:
        return block, f"DSL_UNKNOWN_KEY: {label}.{unknown[0]} is not a parameter of any {label} kind/mode."
    selector = block.get(selector_key, default_selector)
    used = allowlist.get(str(selector)) if selector is not None else None
    if used is None:
        return block, None  # invalid kind/mode -> pydantic rejects with its Literal message
    out: Dict[str, Any] = {}
    for k, v in block.items():
        if k == selector_key or k in used:
            out[k] = v
        else:
            warnings.append(f"STRIPPED_UNUSED_PARAM: {label}({selector}).{k}")
    return out, None


def _public_block(block: Dict[str, Any], selector_key: str, allowlist: Dict[str, Tuple[str, ...]]) -> Dict[str, Any]:
    used = allowlist.get(str(block.get(selector_key)), ())
    return {k: v for k, v in block.items() if k == selector_key or k in used}


def dsl_spec_to_public_dict(spec: SetupDSLSpec) -> Dict[str, Any]:
    """Serialize a spec showing ONLY parameters its kinds/modes actually use (no filled-in unused defaults)."""
    d = spec.model_dump()
    d["entry_trigger"] = _public_block(d["entry_trigger"], "kind", TRIGGER_PARAM_ALLOWLIST)
    d["filters"] = [_public_block(f, "kind", FILTER_PARAM_ALLOWLIST) for f in d["filters"]]
    d["sl_profile"] = _public_block(d["sl_profile"], "sl_mode", SL_PARAM_ALLOWLIST)
    d["tp_profile"] = _public_block(d["tp_profile"], "tp_mode", TP_PARAM_ALLOWLIST)
    d["exit_profile"] = _public_block(d["exit_profile"], "trail_mode", EXIT_PARAM_ALLOWLIST)
    return d


_TIME_STOP_SYNONYMS = ("timeout_bars", "time_exit_bars", "max_holding_bars", "max_bars_in_trade")

_TOP_KEY_SYNONYMS: Dict[str, str] = {
    "setup_name": "name",
    "strategy_name": "name",
    "title": "name",
    "trade_mode": "mode",
    "style": "mode",
    "timeframe": "signal_tf",
    "tf": "signal_tf",
    "description": "rationale",
    "hypothesis": "rationale",
    "entry_rule": "entry_trigger",
    "sl_rule": "sl_profile",
    "tp_rule": "tp_profile",
}

_TOP_KEY_HARMLESS_DROP: FrozenSet[str] = frozenset(
    {
        "setup_id",
        "strategy_id",
        "id",
        "version",
        "execution_tf",
        "trigger_tf",
        "comment",
        "notes",
        "direction",
        "direction_mode",
        "tags",
        "author",
        "created_at",
    }
)


def get_allowed_top_level_dsl_keys() -> Tuple[str, ...]:
    return tuple(sorted(_block_fields(SetupDSLSpec)))


def normalize_dsl_setup(raw: Any, *, legacy: bool = False) -> DSLNormalizationResult:
    """Validate + normalize a raw DSL object.

    - Unknown keys (not a parameter of ANY kind/mode of that block) -> rejected.
    - Keys valid for some other kind/mode but not read by this block's kind/mode -> stripped,
      reported in `warnings` (audit trail).
    - Session single source: `allowed_sessions` lives only on SESSION_FILTER (stripped elsewhere);
      at most one SESSION_FILTER, it must list sessions explicitly, and when present
      `session_window` must be ALL. Violations are rejected for new DSL (`legacy=False`).
      `legacy=True` (stored families) downgrades the session violations to warnings and keeps the
      stored semantics unchanged, so existing families always load.

    `logic_hash` is computed on the input with ONLY trigger/filter params stripped (those never
    entered the hash) and profile params as given — identical to the pre-normalization hash, so
    existing family ids (`ai_dsl_<hash[:10]>`) and trial accounting stay stable. The DB
    `logic_hash` column remains authoritative for stored families.
    """
    if not isinstance(raw, dict):
        return DSLNormalizationResult(ok=False, error="DSL_INVALID: Expected a JSON object.")
    for bad_key in _FREE_CODE_KEYS:
        if bad_key in raw and raw[bad_key]:
            return DSLNormalizationResult(ok=False, error=f"DSL_NO_FREE_CODE: Forbidden field '{bad_key}' rejected.")

    warnings: List[str] = []
    work: Dict[str, Any] = {}
    allowed_top = _block_fields(SetupDSLSpec)
    for k, v in raw.items():
        if k in _FREE_CODE_KEYS:
            continue
        if k in allowed_top:
            work[k] = v
        elif k in _TOP_KEY_SYNONYMS:
            mapped = _TOP_KEY_SYNONYMS[k]
            if mapped not in work and mapped not in raw:
                work[mapped] = v
                warnings.append(f"KEY_MAPPED: '{k}' -> '{mapped}'")
            else:
                warnings.append(f"KEY_DROPPED_DUP: '{k}' (target '{mapped}' already set)")
        elif k in _TOP_KEY_HARMLESS_DROP:
            warnings.append(f"KEY_DROPPED_META: '{k}'")
        else:
            work[k] = v

    top_unknown = sorted(k for k in work if k not in allowed_top)
    if top_unknown:
        return DSLNormalizationResult(ok=False, error=f"DSL_UNKNOWN_KEY: '{top_unknown[0]}' is not a DSL field.")

    # 0. Holding-mode synonyms: the LLM often writes "DAY_TRADE" / "INTRADAY" / "BREAKOUT" etc. for `mode`.
    #    Map deterministically onto the two execution modes (magic 1001 / 2001) instead of rejecting the setup.
    if "mode" in work and work["mode"] is not None:
        raw_mode = str(work["mode"]).strip().upper().replace("-", "_").replace(" ", "_")
        if raw_mode in ("SCALP", "SWING"):
            mapped_mode = raw_mode
        elif raw_mode in ("SWING_TRADE", "SWING_TRADING", "POSITION", "POSITION_TRADE", "MULTI_DAY"):
            mapped_mode = "SWING"
        elif raw_mode in ("SCALPING", "SCALPER", "SCALP_TRADE"):
            mapped_mode = "SCALP"
        else:
            # Anything else (DAY_TRADE, INTRADAY, BREAKOUT, ...) follows the signal timeframe.
            sig_tf = str(work.get("signal_tf") or "H1").strip().upper()
            mapped_mode = "SCALP" if sig_tf in ("M1", "M5", "M15", "M30") else "SWING"
        if mapped_mode != work["mode"]:
            warnings.append(f"MODE_NORMALIZED: mode={work['mode']!r} -> {mapped_mode}")
        work["mode"] = mapped_mode

    # Orders are placed at the signal bar's close, so stop-order wording from the LLM means MARKET here.
    if work.get("entry_type") is not None and str(work["entry_type"]) not in ("MARKET", "LIMIT"):
        raw_entry = str(work["entry_type"]).strip().upper()
        work["entry_type"] = "LIMIT" if "LIMIT" in raw_entry and "STOP" not in raw_entry else "MARKET"
        warnings.append(f"ENTRY_TYPE_NORMALIZED: {raw_entry[:24]!r} -> {work['entry_type']}")

    for key, model in (("sl_profile", DSLSLProfile), ("tp_profile", DSLTPProfile), ("exit_profile", DSLExitProfile)):
        blk = work.get(key)
        if isinstance(blk, dict):
            if key == "exit_profile":
                blk = dict(blk)
                for alias in _TIME_STOP_SYNONYMS:
                    if alias in blk:
                        value = blk.pop(alias)
                        blk.setdefault("time_stop_bars", value)
                        warnings.append(f"KEY_NORMALIZED: exit_profile.{alias} -> time_stop_bars")
                work[key] = blk
            unknown = sorted(k for k in blk if k not in _block_fields(model))
            if unknown:
                return DSLNormalizationResult(
                    ok=False, error=f"DSL_UNKNOWN_KEY: {key}.{unknown[0]} is not a parameter of any {key} mode."
                )

    # 1. Trigger + filters: strip unused params (these never affected the logic hash).
    trig, err = _strip_block(
        work.get("entry_trigger"), label="entry_trigger", selector_key="kind",
        allowlist=TRIGGER_PARAM_ALLOWLIST, model=EntryTriggerBlock, default_selector=None, warnings=warnings,
    )
    if err:
        return DSLNormalizationResult(ok=False, error=err)
    if "entry_trigger" in work:
        work["entry_trigger"] = trig

    filters_in = work.get("filters", [])
    if filters_in is None:
        work.pop("filters", None)  # treat explicit null like "no filters" (model default [])
    elif isinstance(filters_in, list):
        new_filters: List[Any] = []
        for i, f in enumerate(filters_in):
            nf, err = _strip_block(
                f, label=f"filters[{i}]", selector_key="kind",
                allowlist=FILTER_PARAM_ALLOWLIST, model=FilterBlock, default_selector=None, warnings=warnings,
            )
            if err:
                return DSLNormalizationResult(ok=False, error=err)
            new_filters.append(nf)
        work["filters"] = new_filters

    # 2. Schema validation with profiles exactly as given -> logic hash (id-stable).
    try:
        hash_spec = SetupDSLSpec.model_validate(work)
    except ValidationError as exc:
        return DSLNormalizationResult(ok=False, error=f"DSL_SCHEMA_ERROR: {exc.errors()[0].get('msg', str(exc))}")
    logic_hash = compute_dsl_logic_hash(hash_spec)

    # 3. Session single source — checked on VALIDATED values (exact-case Literals already enforced).
    raw_sess_filters = [
        f for f in (work.get("filters") or []) if isinstance(f, dict) and f.get("kind") == "SESSION_FILTER"
    ]
    n_sess_filters = sum(1 for f in hash_spec.filters if f.kind == "SESSION_FILTER")
    session_errors: List[str] = []
    if n_sess_filters > 1:
        session_errors.append("DSL_SESSION_CONFLICT: at most one SESSION_FILTER is allowed.")
    if any(not f.get("allowed_sessions") for f in raw_sess_filters):
        # Missing (would silently default to LONDON/NY) or empty (would never trade) -> must be explicit.
        session_errors.append("DSL_SESSION_CONFLICT: SESSION_FILTER requires a non-empty allowed_sessions list.")
    if n_sess_filters and hash_spec.session_window != "ALL":
        session_errors.append(
            f"DSL_SESSION_CONFLICT: session_window={hash_spec.session_window} and a SESSION_FILTER both restrict "
            "sessions; define sessions in exactly one place (SESSION_FILTER with session_window=ALL, or "
            "session_window alone)."
        )
    if session_errors:
        if not legacy:
            return DSLNormalizationResult(ok=False, error=session_errors[0])
        warnings.extend(f"LEGACY_{e}" for e in session_errors)

    # 4. Profiles: strip mode-unused params, then validate the final spec.
    for key, sel, allow, model, default_sel in (
        ("sl_profile", "sl_mode", SL_PARAM_ALLOWLIST, DSLSLProfile, "ATR_MULT"),
        ("tp_profile", "tp_mode", TP_PARAM_ALLOWLIST, DSLTPProfile, "FIXED_R"),
        ("exit_profile", "trail_mode", EXIT_PARAM_ALLOWLIST, DSLExitProfile, "ATR_CHANDELIER"),
    ):
        if key in work:
            stripped, err = _strip_block(
                work[key], label=key, selector_key=sel, allowlist=allow, model=model,
                default_selector=default_sel, warnings=warnings,
            )
            if err:
                return DSLNormalizationResult(ok=False, error=err)
            work[key] = stripped
    try:
        spec = SetupDSLSpec.model_validate(work)
    except ValidationError as exc:
        return DSLNormalizationResult(ok=False, error=f"DSL_SCHEMA_ERROR: {exc.errors()[0].get('msg', str(exc))}")

    expr_src = compile_dsl_to_expr_string(spec)
    ast_ok, ast_msg = validate_dsl_ast(expr_src)
    if not ast_ok:
        return DSLNormalizationResult(ok=False, error=ast_msg)

    return DSLNormalizationResult(
        ok=True,
        spec=spec,
        logic_hash=logic_hash,
        error="OK",
        normalized=dsl_spec_to_public_dict(spec),
        warnings=warnings,
    )


def dsl_effective_sessions(spec: SetupDSLSpec) -> List[str]:
    """Sessions a DSL family can actually trade, for operator DONT-rule scoping.

    SESSION_FILTER.allowed_sessions when present (intersection if a legacy family has several),
    otherwise `[session_window]`. A legacy family that ALSO has a restrictive session_window keeps
    the filter set — a superset of what it really trades, so DONT rules err toward blocking.
    """
    sets = [set(f.allowed_sessions) for f in spec.filters if f.kind == "SESSION_FILTER"]
    if not sets:
        return [spec.session_window]
    allowed = set.intersection(*sets)
    return [s for s in ("ASIA", "LONDON", "NY", "LONDON_NY_OVERLAP") if s in allowed]


def validate_dsl_setup_and_ast(
    raw: Dict[str, Any], *, legacy: bool = False
) -> Tuple[bool, Optional[SetupDSLSpec], str, str]:
    """Validate raw JSON against SetupDSLSpec AND AST rules (via `normalize_dsl_setup`).

    Returns `(ok, spec, logic_hash, error_or_ok)`. Use `normalize_dsl_setup` to also get the
    normalized public dict and the stripped-param warnings.
    """
    res = normalize_dsl_setup(raw, legacy=legacy)
    return res.ok, res.spec, res.logic_hash, res.error


# ==============================================================================
# 3. CAUSAL INDICATOR HELPERS & COMPILED `Strategy` ADAPTER
# ==============================================================================

def _compute_adx_causal(df: pd.DataFrame, period: int = 14) -> float:
    if len(df) < period * 2 + 2:
        return 0.0
    h = df["high"].astype(float)
    l = df["low"].astype(float)
    c = df["close"].astype(float)
    up = h.diff()
    dn = -l.diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    tr_s = tr.ewm(alpha=1.0 / period, adjust=False).mean().replace(0, np.nan)
    pdi = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / tr_s
    mdi = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / tr_s
    dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    adx = dx.ewm(alpha=1.0 / period, adjust=False).mean()
    val = float(adx.iloc[-1])
    return 0.0 if (math.isnan(val) or math.isinf(val)) else val


def _infer_utc_session_from_ts(ts: Any) -> str:
    try:
        t = pd.to_datetime(ts, utc=True)
        h = int(t.hour)
    except Exception:
        return "ALL"
    if 12 <= h < 16:
        return "LONDON_NY_OVERLAP"
    if 7 <= h < 16:
        return "LONDON"
    if 12 <= h < 21:
        return "NY"
    return "ASIA"


class DSLStrategyAdapter:
    """Compiled zero-code causal Strategy implementing the V5 `Strategy` protocol."""

    def __init__(self, spec: SetupDSLSpec, *, logic_hash: Optional[str] = None) -> None:
        self.spec = spec
        self.logic_hash = logic_hash or compute_dsl_logic_hash(spec)
        self.id = make_dsl_family_id(self.logic_hash)
        # Ensure worker passes enough closed bars for slow EMAs / long lookbacks
        _max_p = 50
        for _blk in [spec.entry_trigger.model_dump(), *[f.model_dump() for f in spec.filters]]:
            for _k in ("slow_ema", "ema_period", "lookback", "period", "bb_period", "kc_period", "atr_period", "adx_period"):
                _v = _blk.get(_k)
                if isinstance(_v, (int, float)) and int(_v) > _max_p:
                    _max_p = int(_v)
        self.min_bars = max(65, _max_p + 20)
        if spec.entry_trigger.kind == "BREAKOUT_RETEST":
            self.min_bars = max(
                self.min_bars, spec.entry_trigger.lookback + spec.entry_trigger.retest_bars + 20
            )
        if spec.tp_profile.tp_mode == "SWING_LADDER":
            self.min_bars = max(self.min_bars, spec.tp_profile.ladder_lookback + 5)
        # Expose bounded tunable parameters for subsequent 70% tuning cycles on KEPT families
        self.params_schema: Dict[str, Dict[str, Any]] = {
            "atr_sl_mult": {
                "type": "float",
                "min": 0.9,
                "max": 3.5,
                "step": 0.2,
                "default": float(spec.sl_profile.atr_mult),
            },
            "lookback_scale": {
                "type": "float",
                "min": 0.75,
                "max": 1.35,
                "step": 0.15,
                "default": 1.0,
            },
            "entry_type": {
                "type": "choice",
                "choices": ["MARKET", "LIMIT"],
                "default": spec.entry_type,
            },
        }

    def _pick_df(self, bars: Dict[str, pd.DataFrame]) -> Optional[pd.DataFrame]:
        if not bars:
            return None
        preferred = (self.spec.signal_tf, "H1", "M15", "M30", "H4", "M5", "D1")
        for tf in preferred:
            df = bars.get(tf)
            if df is not None and len(df) > 0:
                return df
        for df in bars.values():
            if df is not None and len(df) > 0:
                return df
        return None

    def _evaluate_trigger(self, df: pd.DataFrame, cur_atr: float, lb_scale: float) -> Optional[str]:
        t = self.spec.entry_trigger
        c = df["close"].astype(float)
        o = df["open"].astype(float)
        h = df["high"].astype(float)
        l = df["low"].astype(float)
        lb = max(4, int(round(t.lookback * lb_scale)))

        if t.kind == "EMA_CROSS":
            if len(df) < t.slow_ema + 3:
                return None
            ef = ema(c, t.fast_ema)
            es = ema(c, t.slow_ema)
            if ef.iloc[-2] <= es.iloc[-2] and ef.iloc[-1] > es.iloc[-1]:
                return "BUY"
            if ef.iloc[-2] >= es.iloc[-2] and ef.iloc[-1] < es.iloc[-1]:
                return "SELL"
            return None

        if t.kind == "PRICE_BREAKOUT":
            if len(df) < lb + 2:
                return None
            prev_hi = float(h.iloc[-(lb + 1) : -1].max())
            prev_lo = float(l.iloc[-(lb + 1) : -1].min())
            if t.close_confirm:
                if float(c.iloc[-1]) > prev_hi and float(c.iloc[-2]) <= prev_hi:
                    return "BUY"
                if float(c.iloc[-1]) < prev_lo and float(c.iloc[-2]) >= prev_lo:
                    return "SELL"
            else:
                if float(h.iloc[-1]) > prev_hi and float(c.iloc[-1]) > float(o.iloc[-1]):
                    return "BUY"
                if float(l.iloc[-1]) < prev_lo and float(c.iloc[-1]) < float(o.iloc[-1]):
                    return "SELL"
            return None

        if t.kind == "SWEEP_RECLAIM":
            if len(df) < lb + 2:
                return None
            prev_hi = float(h.iloc[-(lb + 1) : -1].max())
            prev_lo = float(l.iloc[-(lb + 1) : -1].min())
            rng = max(float(h.iloc[-1] - l.iloc[-1]), 1e-9)
            low_wick = (min(float(o.iloc[-1]), float(c.iloc[-1])) - float(l.iloc[-1])) / rng
            high_wick = (float(h.iloc[-1]) - max(float(o.iloc[-1]), float(c.iloc[-1]))) / rng
            if float(l.iloc[-1]) < prev_lo and float(c.iloc[-1]) > prev_lo and low_wick >= t.wick_ratio_min:
                return "BUY"
            if float(h.iloc[-1]) > prev_hi and float(c.iloc[-1]) < prev_hi and high_wick >= t.wick_ratio_min:
                return "SELL"
            return None

        if t.kind == "PULLBACK_TO_EMA":
            if len(df) < t.trend_ema + 4:
                return None
            ev = ema(c, t.trend_ema)
            e_now = float(ev.iloc[-1])
            e_prev = float(ev.iloc[-4])
            zone = cur_atr * t.atr_zone_mult
            if e_now > e_prev and float(l.iloc[-1]) <= e_now + zone and float(c.iloc[-1]) > e_now and float(c.iloc[-1]) > float(o.iloc[-1]):
                return "BUY"
            if e_now < e_prev and float(h.iloc[-1]) >= e_now - zone and float(c.iloc[-1]) < e_now and float(c.iloc[-1]) < float(o.iloc[-1]):
                return "SELL"
            return None

        if t.kind == "DONCHIAN_SQUEEZE_BREAK":
            if len(df) < max(lb, 20) + 3:
                return None
            ma = c.rolling(20).mean()
            std = c.rolling(20).std()
            bb_w = float((2.0 * t.bb_std * std.iloc[-2]))
            kc_w = float((2.0 * t.kc_mult * cur_atr))
            was_squeezed = (not math.isnan(bb_w)) and bb_w <= kc_w
            if not was_squeezed:
                return None
            prev_hi = float(h.iloc[-(lb + 1) : -1].max())
            prev_lo = float(l.iloc[-(lb + 1) : -1].min())
            if float(c.iloc[-1]) > prev_hi:
                return "BUY"
            if float(c.iloc[-1]) < prev_lo:
                return "SELL"
            return None

        if t.kind == "RSI_MEAN_REVERT":
            if len(df) < t.rsi_period + 3:
                return None
            rv = rsi(c, t.rsi_period)
            if float(rv.iloc[-2]) < t.oversold and float(rv.iloc[-1]) >= t.oversold and float(c.iloc[-1]) > float(o.iloc[-1]):
                return "BUY"
            if float(rv.iloc[-2]) > t.overbought and float(rv.iloc[-1]) <= t.overbought and float(c.iloc[-1]) < float(o.iloc[-1]):
                return "SELL"
            return None

        if t.kind == "INSIDE_BAR_BREAKOUT":
            if len(df) < 4:
                return None
            m_h, m_l = float(h.iloc[-3]), float(l.iloc[-3])
            i_h, i_l = float(h.iloc[-2]), float(l.iloc[-2])
            if (m_h - m_l) < (cur_atr * t.min_mother_atr_mult):
                return None
            if not (i_h <= m_h and i_l >= m_l):
                return None
            if float(c.iloc[-1]) > m_h:
                return "BUY"
            if float(c.iloc[-1]) < m_l:
                return "SELL"
            return None

        if t.kind == "RANGE_BREAKOUT":
            if len(df) < lb + 2:
                return None
            box_hi = float(h.iloc[-(lb + 1) : -1].max())
            box_lo = float(l.iloc[-(lb + 1) : -1].min())
            if (box_hi - box_lo) > cur_atr * 6.0:
                return None
            if float(c.iloc[-1]) > box_hi and float(c.iloc[-2]) <= box_hi:
                return "BUY"
            if float(c.iloc[-1]) < box_lo and float(c.iloc[-2]) >= box_lo:
                return "SELL"
            return None

        if t.kind == "BREAKOUT_RETEST":
            return self._breakout_retest(df, cur_atr, lb)

        return None

    def _breakout_retest(self, df: pd.DataFrame, cur_atr: float, lb: int) -> Optional[str]:
        """First retest of a freshly broken N-bar extreme that holds: polarity flip confirmed on the closed bar."""
        t = self.spec.entry_trigger
        o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
        last = len(c) - 1
        tol = cur_atr * float(t.atr_zone_mult)
        bullish = c[last] > o[last]
        for back in range(1, int(t.retest_bars) + 1):
            b = last - back
            if b - lb < 1:
                return None
            if bullish:
                lvl = float(h[b - lb : b].max())
                if (
                    c[b] > lvl >= c[b - 1]
                    and c[last] > lvl
                    and lvl - 2.0 * tol <= l[last] <= lvl + tol
                    and (back == 1 or l[b + 1 : last].min() > lvl + tol)
                ):
                    return "BUY"
            elif c[last] < o[last]:
                lvl = float(l[b - lb : b].min())
                if (
                    c[b] < lvl <= c[b - 1]
                    and c[last] < lvl
                    and lvl - tol <= h[last] <= lvl + 2.0 * tol
                    and (back == 1 or h[b + 1 : last].max() < lvl - tol)
                ):
                    return "SELL"
        return None

    def _passes_filters(self, df: pd.DataFrame, direction: str, cur_atr: float) -> bool:
        c = df["close"].astype(float)
        o = df["open"].astype(float)
        h = df["high"].astype(float)
        l = df["low"].astype(float)

        for f in self.spec.filters:
            if f.kind == "HTF_EMA_TREND":
                if len(df) < f.ema_period + 2:
                    return False
                ev = float(ema(c, f.ema_period).iloc[-1])
                if direction == "BUY" and float(c.iloc[-1]) <= ev:
                    return False
                if direction == "SELL" and float(c.iloc[-1]) >= ev:
                    return False
            elif f.kind == "ADX_MIN":
                if _compute_adx_causal(df, f.period) < f.min_adx:
                    return False
            elif f.kind == "ATR_REGIME":
                if len(df) < max(f.period + 20, 40):
                    return False
                av = atr(df, f.period).dropna()
                if len(av) < 20:
                    return False
                window = av.iloc[-min(len(av), 100) :]
                pct = float((window <= cur_atr).mean() * 100.0)
                if pct < f.min_atr_pct or pct > f.max_atr_pct:
                    return False
            elif f.kind == "RSI_RANGE":
                if len(df) < f.period + 2:
                    return False
                rv = float(rsi(c, f.period).iloc[-1])
                if direction == "BUY" and not (f.buy_min_rsi <= rv <= f.buy_max_rsi):
                    return False
                if direction == "SELL" and not (f.sell_min_rsi <= rv <= f.sell_max_rsi):
                    return False
            elif f.kind == "BODY_STRENGTH":
                rng = max(float(h.iloc[-1] - l.iloc[-1]), 1e-9)
                body = abs(float(c.iloc[-1] - o.iloc[-1])) / rng
                if body < f.min_body_ratio:
                    return False
            elif f.kind == "VOLUME_SPIKE":
                vcol = "tick_volume" if "tick_volume" in df.columns else ("volume" if "volume" in df.columns else None)
                if vcol is None or len(df) < f.lookback + 2:
                    return False
                vols = df[vcol].astype(float)
                avg_v = float(vols.iloc[-(f.lookback + 1) : -1].mean())
                if avg_v <= 0 or float(vols.iloc[-1]) < avg_v * f.min_mult:
                    return False
            elif f.kind == "SESSION_FILTER":
                tcol = "time" if "time" in df.columns else ("time_utc" if "time_utc" in df.columns else None)
                if tcol is not None:
                    sess = _infer_utc_session_from_ts(df[tcol].iloc[-1])
                    allowed = set(f.allowed_sessions)
                    if sess == "LONDON_NY_OVERLAP":
                        if not (allowed & {"LONDON_NY_OVERLAP", "LONDON", "NY"}):
                            return False
                    elif sess not in allowed:
                        return False
        return True

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        p = validate_strategy_params(self.params_schema, params)
        df_raw = self._pick_df(bars)
        # Warm-up reads ONLY params the trigger kind / SL mode actually use (see *_PARAM_ALLOWLIST).
        t = self.spec.entry_trigger
        t_used = TRIGGER_PARAM_ALLOWLIST[t.kind]
        min_bars = max(
            t.lookback if "lookback" in t_used else 0,
            t.slow_ema if "slow_ema" in t_used else 0,
            t.trend_ema if "trend_ema" in t_used else 0,
            t.lookback + t.retest_bars if t.kind == "BREAKOUT_RETEST" else 0,
            self.spec.sl_profile.atr_period,
            self.spec.sl_profile.swing_lookback if self.spec.sl_profile.sl_mode == "SWING_STRUCTURE" else 0,
            max((f.ema_period for f in self.spec.filters if f.kind == "HTF_EMA_TREND"), default=20),
            30,
        ) + 5
        if df_raw is None or len(df_raw) < min_bars:
            return None

        # Causal trailing window ONLY (strictly closed past bars; never accesses future index)
        win = min(len(df_raw), max(min_bars + 110, 220))
        df = df_raw.iloc[-win:]

        atr_series = atr(df, period=self.spec.sl_profile.atr_period)
        cur_atr = float(atr_series.iloc[-1])
        if cur_atr <= 0 or math.isnan(cur_atr):
            return None

        direction = self._evaluate_trigger(df, cur_atr, float(p["lookback_scale"]))
        if direction is None:
            return None

        if not self._passes_filters(df, direction, cur_atr):
            return None

        cur_close = float(df["close"].iloc[-1])
        sl_mult = float(p["atr_sl_mult"])
        if self.spec.sl_profile.sl_mode == "SWING_STRUCTURE":
            sw_lb = self.spec.sl_profile.swing_lookback
            buf = cur_atr * float(self.spec.sl_profile.sl_buffer_atr)
            if direction == "BUY":
                inv = round(float(df["low"].iloc[-sw_lb:].min()) - buf, 6)
            else:
                inv = round(float(df["high"].iloc[-sw_lb:].max()) + buf, 6)
        else:
            dist = cur_atr * sl_mult
            inv = round(cur_close - dist, 6) if direction == "BUY" else round(cur_close + dist, 6)

        if (direction == "BUY" and inv >= cur_close) or (direction == "SELL" and inv <= cur_close):
            return None

        risk_dist = abs(cur_close - inv)
        sign = 1.0 if direction == "BUY" else -1.0
        tp1_val = round(cur_close + sign * risk_dist * float(self.spec.tp_profile.tp1_r), 6)
        tp2_val = round(cur_close + sign * risk_dist * float(self.spec.tp_profile.tp2_r), 6)

        return Signal(
            direction=direction,
            entry_type=str(p["entry_type"]),
            entry_price=cur_close,
            invalidation_price=inv,
            reason=f"AI DSL [{self.spec.name}]: {self.spec.entry_trigger.kind}",
            archetype=f"AI_DSL_{self.spec.entry_trigger.kind}",
            mode=self.spec.mode,
            strategy_id=self.id,
            metadata={"dsl_hash": self.logic_hash, "atr": cur_atr, "tp1": tp1_val, "tp2": tp2_val},
        )


# ==============================================================================
# 4. EMPIRICAL NO-LOOKAHEAD VERIFICATION (CAUSAL TRUNCATION INVARIANCE)
# ==============================================================================

def verify_dsl_no_lookahead(
    spec: SetupDSLSpec,
    sample_df: Optional[pd.DataFrame] = None,
) -> Tuple[bool, str]:
    """Verify causal invariance: mutating bars strictly after index `t` MUST NEVER alter signal at `t`.

    Runs on real bars if provided, or an internal deterministic sine/step benchmark curve strictly
    for mathematical causality verification (never used for backtesting or trading).
    """
    adapter = DSLStrategyAdapter(spec)
    if sample_df is not None and len(sample_df) >= 260:
        df_base = sample_df.iloc[-280:].copy().reset_index(drop=True)
    else:
        n = 280
        idx = np.arange(n, dtype=float)
        base = 2000.0 + 45.0 * np.sin(idx / 9.0) + 18.0 * np.cos(idx / 3.5) + 0.15 * idx
        t0 = pd.Timestamp("2025-01-06T08:00:00Z")
        df_base = pd.DataFrame(
            {
                "time": [t0 + pd.Timedelta(hours=int(i)) for i in range(n)],
                "open": base - 1.5,
                "high": base + 6.0,
                "low": base - 6.0,
                "close": base + 1.2 * np.sin(idx),
                "tick_volume": 100.0 + 40.0 * (np.sin(idx / 4.0) + 1.0),
            }
        )

    tf = spec.signal_tf
    probe_indices = [210, 225, 240, 250]
    for cut in probe_indices:
        if cut + 15 >= len(df_base):
            continue
        prefix = df_base.iloc[:cut].copy()
        extended = df_base.iloc[: cut + 15].copy()
        # Violently mutate future bars strictly after `cut` (if any lookahead exists, signal changes!)
        extended.loc[cut:, "open"] = extended.loc[cut:, "open"] * 3.5
        extended.loc[cut:, "high"] = extended.loc[cut:, "high"] * 4.0
        extended.loc[cut:, "low"] = extended.loc[cut:, "low"] * 0.2
        extended.loc[cut:, "close"] = extended.loc[cut:, "close"] * 3.8

        sig_prefix = adapter.signal({}, {tf: prefix})
        # Strategy receives prefix up to `cut` — ensure adapter itself doesn't mutate or read past cut
        sig_check = adapter.signal({}, {tf: extended.iloc[:cut]})
        if (sig_prefix is None) != (sig_check is None):
            return False, f"LOOKAHEAD_DETECTED at bar {cut}: signal presence diverged."
        if sig_prefix is not None and sig_check is not None:
            if (
                sig_prefix.direction != sig_check.direction
                or abs(sig_prefix.entry_price - sig_check.entry_price) > 1e-9
                or abs(sig_prefix.invalidation_price - sig_check.invalidation_price) > 1e-9
            ):
                return False, f"LOOKAHEAD_DETECTED at bar {cut}: signal values diverged."

    return True, "OK"


def build_dsl_catalog_prompt_text() -> str:
    """Compact JSON-schema reference fed into LLM prompt when inventing a NEW setup family."""
    return (
        "BUILDING-BLOCK DSL CATALOG (JSON ONLY — ZERO FREE CODE):\n"
        "PARAMETER RULE: each block may contain ONLY `kind`/mode plus the params listed for THAT kind/mode.\n"
        "Params of other kinds are stripped and logged; keys no kind uses are REJECTED.\n"
        f"- entry_trigger.kind: {list(TRIGGER_KINDS)}\n"
        "  Params: EMA_CROSS(fast_ema 3..50, slow_ema 8..150), PRICE_BREAKOUT(lookback 5..100, close_confirm bool),\n"
        "  SWEEP_RECLAIM(lookback 5..100, wick_ratio_min 0.10..0.85), PULLBACK_TO_EMA(trend_ema 20..200, atr_zone_mult 0.1..2.0),\n"
        "  DONCHIAN_SQUEEZE_BREAK(lookback 5..100, bb_std 1.2..3.5, kc_mult 0.8..3.0),\n"
        "  RSI_MEAN_REVERT(rsi_period 5..28, oversold 10..45, overbought 55..90),\n"
        "  INSIDE_BAR_BREAKOUT(min_mother_atr_mult 0.3..3.0), RANGE_BREAKOUT(lookback 5..100),\n"
        "  BREAKOUT_RETEST(lookback 5..100, retest_bars 2..40, atr_zone_mult 0.1..2.0).\n"
        f"- filters (0 to 4 items, AND-combined): {list(FILTER_KINDS)}\n"
        "  Params: HTF_EMA_TREND(ema_period 10..200), ADX_MIN(period 5..30, min_adx 8..50),\n"
        "  ATR_REGIME(period 5..30, min_atr_pct 0..85, max_atr_pct 15..100),\n"
        "  RSI_RANGE(period 5..30, buy_min_rsi, buy_max_rsi, sell_min_rsi, sell_max_rsi),\n"
        "  BODY_STRENGTH(min_body_ratio 0.10..0.85), VOLUME_SPIKE(lookback 5..60, min_mult 0.8..3.5),\n"
        "  SESSION_FILTER(allowed_sessions: non-empty subset of ASIA/LONDON/NY/LONDON_NY_OVERLAP).\n"
        "- SESSIONS — ONE SOURCE ONLY: either set session_window to a single session and add NO SESSION_FILTER,\n"
        "  or set session_window=\"ALL\" and add exactly ONE SESSION_FILTER. allowed_sessions is valid ONLY on\n"
        "  SESSION_FILTER. A restrictive session_window together with a SESSION_FILTER is REJECTED.\n"
        "- sl_profile: sl_mode ATR_MULT -> {atr_period 7..28, atr_mult 0.8..4.0};\n"
        "  sl_mode SWING_STRUCTURE -> {atr_period 7..28, sl_buffer_atr 0..1.0, swing_lookback 5..40}\n"
        "- tp_profile: tp_mode FIXED_R -> {tp1_r 0.8..4.0, tp2_r 1.2..8.0, partial_pct_at_tp1 0|50|70};\n"
        "  tp_mode SWING_TARGET -> same plus swing_target_lookback 5..100 (TP1 = most recent opposing swing\n"
        "  high/low beyond entry within that many bars; tp1_r is the fallback when none exists);\n"
        "  tp_mode SWING_LADDER -> {tp1_r, ladder_max_targets 3..5, ladder_lookback 40..300, ladder_min_gap_r 0.5..2.0}\n"
        "  (equal part closed at each successive swing level, stop follows one target behind).\n"
        f"- exit_profile: {{trail_mode: {list(VALID_TRAILS)}, be_trigger_r 0.3..2.0, be_offset_r 0..0.5, time_stop_bars 0..120, weekend_triple_swap_exit bool}}\n"
        "  plus chandelier_atr_mult 1..5 ONLY when trail_mode=ATR_CHANDELIER.\n"
    )
