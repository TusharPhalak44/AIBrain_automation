"""Breakout-retest research focus: one standalone strategy type with its own entry, stop, targets and exit.

Every strategy enters on the first retest of a broken level (`BREAKOUT_RETEST`), scales out at each successive
swing level (`SWING_LADDER`) and is never mixed with the other setups. The confirmation styles below are part of
its own logic. Pure module (no database, broker or LLM access).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

FOCUS_ALL = "ALL"
FOCUS_BREAKOUT_RETEST = "BREAKOUT_RETEST"
RESEARCH_FOCUSES = (FOCUS_ALL, FOCUS_BREAKOUT_RETEST)

# confirmation style -> label, LLM hint, and the indicator filters used by the built-in templates
CONFIRMATION_STYLES: Dict[str, Dict[str, Any]] = {
    "PRICE": {
        "label": "Price Only",
        "htf": ("NONE",),  # an H4 filter would make it a copy of TREND
        "hint": "no indicator filters at all (filters=[]) and htf_filter=NONE; the broken level and its retest are the whole signal",
        "filters": [[]],
    },
    "TREND": {
        "label": "Trend",
        "hint": "1-2 filters: HTF_EMA_TREND and/or ADX_MIN, so it only trades with an established trend",
        "filters": [
            [{"kind": "HTF_EMA_TREND", "ema_period": 50}],
            [{"kind": "HTF_EMA_TREND", "ema_period": 100}, {"kind": "ADX_MIN", "period": 14, "min_adx": 20}],
        ],
    },
    "MOMENTUM": {
        "label": "Momentum",
        "hint": "1-2 filters: BODY_STRENGTH and/or RSI_RANGE, so the retest candle must push away from the level",
        "filters": [
            [{"kind": "BODY_STRENGTH", "min_body_ratio": 0.45}],
            [
                {"kind": "BODY_STRENGTH", "min_body_ratio": 0.35},
                {"kind": "RSI_RANGE", "period": 14, "buy_min_rsi": 50, "buy_max_rsi": 75, "sell_min_rsi": 25, "sell_max_rsi": 50},
            ],
        ],
    },
    "VOLUME": {
        "label": "Volume",
        "hint": "1-2 filters: VOLUME_SPIKE, optionally with ADX_MIN, so the retest needs participation",
        "filters": [
            [{"kind": "VOLUME_SPIKE", "lookback": 20, "min_mult": 1.1}],
            [{"kind": "VOLUME_SPIKE", "lookback": 20, "min_mult": 1.0}, {"kind": "ADX_MIN", "period": 14, "min_adx": 18}],
        ],
    },
}

_SHAPES: List[Dict[str, Any]] = [
    {"lookback": 20, "retest_bars": 10, "atr_zone_mult": 0.3, "atr_mult": 1.5, "trail": "SWING_PIVOT", "be": 1.0},
    {"lookback": 40, "retest_bars": 16, "atr_zone_mult": 0.4, "atr_mult": 1.8, "trail": "ATR_CHANDELIER", "be": 1.2},
    {"lookback": 12, "retest_bars": 6, "atr_zone_mult": 0.25, "atr_mult": 1.5, "trail": "ATR_CHANDELIER", "be": 1.0},
    {"lookback": 60, "retest_bars": 24, "atr_zone_mult": 0.5, "atr_mult": 2.0, "trail": "SWING_PIVOT", "be": 1.2},
]
_HTF = ("H4", "NONE")


def pick_style(attempt_index: int) -> str:
    """Rotate through the confirmation styles so each gets the same number of attempts."""
    return list(CONFIRMATION_STYLES)[int(attempt_index) % len(CONFIRMATION_STYLES)]


def template_count(style: str) -> int:
    recipe = CONFIRMATION_STYLES[style]
    return len(_SHAPES) * len(recipe["filters"]) * len(recipe.get("htf", _HTF))


def build_template(symbol: str, timeframe: str, style: str, variant: int = 0) -> Dict[str, Any]:
    """Deterministic breakout-retest DSL used when no LLM is available."""
    recipe = CONFIRMATION_STYLES[style]
    v = int(variant) % template_count(style)
    shape = _SHAPES[v % len(_SHAPES)]
    v //= len(_SHAPES)
    filters = recipe["filters"][v % len(recipe["filters"])]
    htf_options = recipe.get("htf", _HTF)
    htf = htf_options[(v // len(recipe["filters"])) % len(htf_options)]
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
        "name": f"{symbol.rstrip('#')} Breakout Retest {recipe['label']} {int(variant) % template_count(style) + 1}",
        "symbol": symbol.upper(),
        "signal_tf": tf,
        "htf_filter": htf,
        "session_window": "ALL",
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
        "rationale": f"Breakout level holds as support/resistance on its first retest ({recipe['label']} confirmation).",
    }


def prompt_block(style: str) -> str:
    recipe = CONFIRMATION_STYLES[style]
    return (
        "FOCUS (mandatory): entry_trigger.kind=BREAKOUT_RETEST and tp_profile.tp_mode=SWING_LADDER, entry_type=MARKET.\n"
        "STANDALONE strategy: do not mix in any other setup, session play, sweep, pullback or squeeze idea.\n"
        f"Confirmation style {recipe['label']}: {recipe['hint']}.\n"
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
