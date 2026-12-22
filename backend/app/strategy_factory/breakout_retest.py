"""Breakout-retest research focus: how the four base setups combine with the retest entry.

Every strategy under this focus enters on the first retest of a broken level (`BREAKOUT_RETEST`) and
scales out at each successive swing level (`SWING_LADDER`). The enabled base setups take turns supplying
the confirming indicators. Pure module (no database, broker or LLM access).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

FOCUS_ALL = "ALL"
FOCUS_BREAKOUT_RETEST = "BREAKOUT_RETEST"
RESEARCH_FOCUSES = (FOCUS_ALL, FOCUS_BREAKOUT_RETEST)

# base setup id -> label, LLM hint, and the indicator filters used by the built-in templates
BASE_SETUP_CONFLUENCE: Dict[str, Dict[str, Any]] = {
    "liquidity_sweep_fvg_v1": {
        "label": "Liquidity Sweep + FVG",
        "hint": "displacement candle: BODY_STRENGTH with ADX_MIN or VOLUME_SPIKE",
        "filters": [
            [{"kind": "BODY_STRENGTH", "min_body_ratio": 0.45}, {"kind": "ADX_MIN", "period": 14, "min_adx": 18}],
            [{"kind": "BODY_STRENGTH", "min_body_ratio": 0.35}, {"kind": "VOLUME_SPIKE", "lookback": 20, "min_mult": 1.1}],
        ],
        "session_window": "ALL",
    },
    "session_breakout_v1": {
        "label": "Session Breakout",
        "hint": "active session only: SESSION_FILTER or session_window, with VOLUME_SPIKE or ADX_MIN",
        "filters": [
            [{"kind": "SESSION_FILTER", "allowed_sessions": ["LONDON", "NY"]}, {"kind": "ADX_MIN", "period": 14, "min_adx": 16}],
            [{"kind": "SESSION_FILTER", "allowed_sessions": ["LONDON", "NY"]}, {"kind": "HTF_EMA_TREND", "ema_period": 50}],
        ],
        "session_window": "ALL",
    },
    "ema_pullback_v1": {
        "label": "EMA Pullback",
        "hint": "trend side only: HTF_EMA_TREND with RSI_RANGE",
        "filters": [
            [
                {"kind": "HTF_EMA_TREND", "ema_period": 50},
                {"kind": "RSI_RANGE", "period": 14, "buy_min_rsi": 45, "buy_max_rsi": 75, "sell_min_rsi": 25, "sell_max_rsi": 55},
            ],
            [{"kind": "HTF_EMA_TREND", "ema_period": 100}, {"kind": "ADX_MIN", "period": 14, "min_adx": 20}],
        ],
        "session_window": "ALL",
    },
    "crypto_volatility_squeeze_v1": {
        "label": "Volatility Squeeze",
        "hint": "break out of quiet conditions: ATR_REGIME with a low or middle percentile band, plus BODY_STRENGTH",
        "filters": [
            [{"kind": "ATR_REGIME", "period": 14, "min_atr_pct": 5, "max_atr_pct": 60}],
            [
                {"kind": "ATR_REGIME", "period": 14, "min_atr_pct": 10, "max_atr_pct": 75},
                {"kind": "BODY_STRENGTH", "min_body_ratio": 0.4},
            ],
        ],
        "session_window": "ALL",
    },
}

_SHAPES: List[Dict[str, Any]] = [
    {"lookback": 20, "retest_bars": 10, "atr_zone_mult": 0.3, "atr_mult": 1.5, "trail": "SWING_PIVOT", "be": 1.0},
    {"lookback": 40, "retest_bars": 16, "atr_zone_mult": 0.4, "atr_mult": 1.8, "trail": "ATR_CHANDELIER", "be": 1.2},
    {"lookback": 12, "retest_bars": 6, "atr_zone_mult": 0.25, "atr_mult": 1.5, "trail": "ATR_CHANDELIER", "be": 1.0},
    {"lookback": 60, "retest_bars": 24, "atr_zone_mult": 0.5, "atr_mult": 2.0, "trail": "SWING_PIVOT", "be": 1.2},
]
_HTF = ("H4", "NONE")


def pick_base_setup(enabled_setups: List[str], attempt_index: int) -> str:
    """Rotate through the enabled base setups that have a confluence recipe."""
    usable = [s for s in enabled_setups if s in BASE_SETUP_CONFLUENCE] or list(BASE_SETUP_CONFLUENCE)
    return usable[int(attempt_index) % len(usable)]


def template_count(base_setup: str) -> int:
    return len(_SHAPES) * len(BASE_SETUP_CONFLUENCE[base_setup]["filters"]) * len(_HTF)


def build_template(symbol: str, timeframe: str, base_setup: str, variant: int = 0) -> Dict[str, Any]:
    """Deterministic breakout-retest DSL used when no LLM is available."""
    recipe = BASE_SETUP_CONFLUENCE[base_setup]
    v = int(variant) % template_count(base_setup)
    shape = _SHAPES[v % len(_SHAPES)]
    v //= len(_SHAPES)
    filters = recipe["filters"][v % len(recipe["filters"])]
    htf = _HTF[(v // len(recipe["filters"])) % len(_HTF)]
    tf = str(timeframe).upper()
    exit_profile: Dict[str, Any] = {
        "trail_mode": shape["trail"],
        "be_trigger_r": shape["be"],
        "be_offset_r": 0.05,
        "time_stop_bars": 0,
        "weekend_triple_swap_exit": True,
    }
    if shape["trail"] == "ATR_CHANDELIER":
        exit_profile["chandelier_atr_mult"] = 3.0
    return {
        "name": f"{symbol.rstrip('#')} Retest + {recipe['label']} {int(variant) % template_count(base_setup) + 1}",
        "symbol": symbol.upper(),
        "signal_tf": tf,
        "htf_filter": htf,
        "session_window": recipe["session_window"],
        "entry_type": "MARKET",
        "mode": "SCALP" if tf in ("M5", "M15", "M30") else "SWING",
        "entry_trigger": {
            "kind": "BREAKOUT_RETEST",
            "lookback": shape["lookback"],
            "retest_bars": shape["retest_bars"],
            "atr_zone_mult": shape["atr_zone_mult"],
        },
        "filters": [dict(f) for f in filters],
        "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": shape["atr_mult"]},
        "tp_profile": {
            "tp_mode": "SWING_LADDER",
            "tp1_r": 1.5,
            "ladder_max_targets": 4,
            "ladder_lookback": 150,
            "ladder_min_gap_r": 0.7,
        },
        "exit_profile": exit_profile,
        "rationale": f"Breakout level holds as support/resistance on its first retest, confirmed by {recipe['label']} conditions.",
    }


def prompt_block(base_setup: str) -> str:
    recipe = BASE_SETUP_CONFLUENCE[base_setup]
    return (
        "FOCUS (mandatory): entry_trigger.kind=BREAKOUT_RETEST and tp_profile.tp_mode=SWING_LADDER, entry_type=MARKET.\n"
        f"Confirm with 1-3 filters built on {recipe['label']}: {recipe['hint']}.\n"
    )


def enforce_focus(raw: Dict[str, Any], *, symbol: str, timeframe: str) -> Dict[str, Any]:
    """Keep an LLM answer on the focus: right pair, timeframe, retest entry and swing-by-swing targets."""
    out = dict(raw)
    out["symbol"], out["signal_tf"], out["entry_type"] = symbol.upper(), timeframe.upper(), "MARKET"
    out.pop("timeframe", None)
    trig = dict(out.get("entry_trigger") or {}) if isinstance(out.get("entry_trigger"), dict) else {}
    if str(trig.get("kind")) != "BREAKOUT_RETEST":
        trig = {"lookback": trig.get("lookback", 20)}
    trig["kind"] = "BREAKOUT_RETEST"
    out["entry_trigger"] = trig
    tp = dict(out.get("tp_profile") or {}) if isinstance(out.get("tp_profile"), dict) else {}
    if str(tp.get("tp_mode")) != "SWING_LADDER":
        tp = {"tp1_r": tp.get("tp1_r", 1.5)}
    tp["tp_mode"] = "SWING_LADDER"
    out["tp_profile"] = tp
    return out


def normalize_focus(value: Optional[str]) -> str:
    v = str(value or FOCUS_ALL).strip().upper()
    return v if v in RESEARCH_FOCUSES else FOCUS_ALL
