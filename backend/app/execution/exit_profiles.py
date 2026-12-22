"""Shared Parameterised Exit Profiles & Monotonic SL Invariant (AIBrain V5 Module B / Phase 3).

Plan Section 4.5:
  - Single monotonic SL invariant helper (`enforce_monotonic_sl`) used by BOTH live
    `PositionManager` and `StrategyBacktester`: a trailing SL ONLY ever moves in the
    trade's favour and NEVER crosses current price.
  - Pure function `next_sl(position_state, bars, params) -> Optional[float]` (and
    `compute_next_sl_detail(...) -> (Optional[float], tier_code, label)`) supporting all
    5 trail modes:
      1. NONE             — BE lock only (optional), no trailing beyond BE.
      2. ATR_CHANDELIER   — highest_high - k * ATR (BUY) / lowest_low + k * ATR (SELL).
      3. SWING_PIVOT      — confirmed M15/chart fractal pivot +/- swing_atr_buffer * ATR.
      4. HWM_TIERS        — 4-Tier HWM profit-protection ladder + M15 runner swing trail.
      5. PARABOLIC_STEP   — Wilder Parabolic SAR step trailing (AF step -> max).
  - Unified bar-step evaluator `step_exit_profile(...)` used directly by
    `StrategyBacktester` and `PositionManager` so live trading and `PIPELINE_REPLAY`
    share one exact implementation with zero duplicated logic.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import math
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

from backend.app.strategy_lab.indicators import atr as calc_atr, swing_highs, swing_lows


VALID_TRAIL_MODES = {
    "NONE",
    "ATR_CHANDELIER",
    "SWING_PIVOT",
    "HWM_TIERS",
    "PARABOLIC_STEP",
}

VALID_PARTIAL_PCTS = {0, 50, 70}


@dataclass
class PositionState:
    """Snapshot of an open position's state for pure exit-profile evaluation."""

    direction: str  # "BUY" | "SELL"
    entry_price: float
    initial_sl: float
    current_sl: float
    tp1: float = 0.0
    tp2: float = 0.0
    lots: float = 0.01
    initial_lots: float = 0.01
    peak_r: float = 0.0
    mfe_r: float = 0.0
    mae_r: float = 0.0
    bars_held: int = 0
    highest_high: float = 0.0
    lowest_low: float = 0.0
    tp1_hit: bool = False
    be_locked: bool = False
    tier_code: str = "TIER_0"
    parabolic_af: float = 0.0
    parabolic_sar: float = 0.0
    opened_at_utc: Optional[datetime] = None
    symbol: str = ""
    mode: str = "SCALP"
    is_24_7: bool = False
    # Swing-by-swing scale-out targets, nearest first (empty = classic TP1/TP2 position)
    targets: List[float] = field(default_factory=list)
    targets_hit: int = 0


@dataclass
class ExitProfileConfig:
    """Parameterised exit profile tested by the Strategy Factory and executed live."""

    be_trigger_r: float = 0.60
    be_offset_r: float = 0.05  # applied as spread_price + be_offset_r * initial_risk
    partial_pct_at_tp1: int = 70  # 0 | 50 | 70
    trail_mode: str = "HWM_TIERS"  # NONE | ATR_CHANDELIER | SWING_PIVOT | HWM_TIERS | PARABOLIC_STEP
    chandelier_atr_mult: float = 2.0
    chandelier_atr_period: int = 14
    swing_left: int = 3
    swing_right: int = 3
    swing_atr_buffer: float = 0.15
    parabolic_step: float = 0.02
    parabolic_max: float = 0.20
    time_stop_bars: int = 0  # 0 = disabled
    weekend_triple_swap_exit: bool = True

    def __post_init__(self) -> None:
        self.trail_mode = (self.trail_mode or "HWM_TIERS").upper()
        if self.trail_mode not in VALID_TRAIL_MODES:
            raise ValueError(
                f"Invalid trail_mode '{self.trail_mode}'. Must be one of {sorted(VALID_TRAIL_MODES)}."
            )
        pct = int(self.partial_pct_at_tp1)
        if pct not in VALID_PARTIAL_PCTS:
            raise ValueError(
                f"Invalid partial_pct_at_tp1={pct}. Must be one of {sorted(VALID_PARTIAL_PCTS)}."
            )
        self.partial_pct_at_tp1 = pct

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ExitProfileConfig":
        if not data:
            return cls()
        if isinstance(data, cls):
            return data
        allowed = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in allowed}
        return cls(**filtered)


@dataclass
class ExitStepResult:
    """Outcome of evaluating one bar against an ExitProfileConfig."""

    sl_hit: bool = False
    tp1_partial: bool = False
    tp2_hit: bool = False
    time_stop_hit: bool = False
    exit_price: float = 0.0
    exit_reason: str = ""
    closed_lots: float = 0.0
    partial_lots: float = 0.0
    new_sl: float = 0.0
    sl_changed: bool = False
    tier_code: str = "TIER_0"
    sl_floor_label: str = "Initial SL"
    # (lots, price) for every scale-out leg filled on this bar (swing-ladder positions only)
    partial_fills: List[Tuple[float, float]] = field(default_factory=list)

    def to_legacy_dict(self) -> Dict[str, Any]:
        """Dict representation compatible with `simulate_position_manager_bar_step` callers."""
        return {
            "sl_hit": self.sl_hit,
            "tp1_partial": self.tp1_partial,
            "tp2_hit": self.tp2_hit,
            "time_stop_hit": self.time_stop_hit,
            "exit_price": self.exit_price,
            "exit_reason": self.exit_reason,
            "closed_lots": self.closed_lots,
            "partial_lots": self.partial_lots,
            "new_sl": self.new_sl,
            "sl_changed": self.sl_changed,
            "tier_code": self.tier_code,
            "sl_floor_label": self.sl_floor_label,
        }


def enforce_monotonic_sl(
    direction: str,
    current_sl: float,
    candidate_sl: Optional[float],
    current_price: float = 0.0,
    digits: int = 2,
    min_stop_dist: float = 0.0,
) -> Optional[float]:
    """Single source of truth for the monotonic SL invariant (Plan Section 4.5).

    Guarantees:
      1. `candidate_sl` is finite and strictly positive.
      2. SL ONLY ever moves in the trade's favour (BUY: strictly higher; SELL: strictly lower).
      3. SL NEVER crosses `current_price` (respecting optional `min_stop_dist`).

    Returns the rounded upgraded SL if strictly better and valid, otherwise `None`.
    """
    if candidate_sl is None:
        return None
    try:
        cand_f = float(candidate_sl)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cand_f) or cand_f <= 0.0:
        return None

    cand = round(cand_f, int(digits))
    cur = float(current_sl or 0.0)
    px = float(current_price or 0.0)
    dist = max(0.0, float(min_stop_dist or 0.0))
    is_buy = (direction or "").upper() == "BUY"

    if is_buy:
        if cur > 0.0 and cand <= cur:
            return None
        if px > 0.0 and (cand >= px or (dist > 0.0 and cand > px - dist)):
            return None
        return cand

    # SELL
    if cur > 0.0 and cand >= cur:
        return None
    if px > 0.0 and (cand <= px or (dist > 0.0 and cand < px + dist)):
        return None
    return cand


def _compute_hwm_raw_candidate(
    direction: str,
    entry_p: float,
    initial_sl: float,
    peak_r: float,
    spread_price: float,
    tp1_p: float = 0.0,
    be_trigger_r: float = 0.60,
    be_offset_r: float = 0.05,
) -> Tuple[Optional[float], str, str]:
    """Pure 4-Tier HWM candidate calculator (supports M15 tight-TP1 < 1.0R proportional scaling)."""
    if entry_p <= 0.0 or initial_sl <= 0.0:
        return None, "TIER_0", "NO SL"

    sl_dist = abs(entry_p - initial_sl)
    if sl_dist <= 0.0:
        return None, "TIER_0", "Initial SL"

    is_buy = (direction or "").upper() == "BUY"
    tp1_r = (abs(tp1_p - entry_p) / sl_dist) if (tp1_p and tp1_p > 0.0) else 0.0

    if 0.0 < tp1_r < 1.0:
        scaled_be = 0.50 * tp1_r
        floor_trigger_r = 0.75 * tp1_r
        floor_lock_r = 0.35 * tp1_r
        if peak_r >= floor_trigger_r:
            tier_code = "TIER_2_HWM_SCALED"
            label = f"+{floor_lock_r:.2f}R Scaled Floor"
            raw_sl = entry_p + (floor_lock_r * sl_dist) if is_buy else entry_p - (floor_lock_r * sl_dist)
        elif peak_r >= scaled_be:
            tier_code = "TIER_1_BE"
            label = "BE Locked (50% TP1)"
            be_buf = spread_price + (be_offset_r * sl_dist)
            raw_sl = entry_p + be_buf if is_buy else entry_p - be_buf
        else:
            return None, "TIER_0", "Initial SL"
    elif peak_r >= 1.00:
        tier_code = "TIER_3_PRE_TP1_65"
        label = "+0.65R Lock"
        raw_sl = entry_p + (0.65 * sl_dist) if is_buy else entry_p - (0.65 * sl_dist)
    elif peak_r >= 0.80:
        tier_code = "TIER_2_HWM_45"
        label = "+0.45R HWM Floor"
        raw_sl = entry_p + (0.45 * sl_dist) if is_buy else entry_p - (0.45 * sl_dist)
    elif be_trigger_r > 0.0 and peak_r >= be_trigger_r:
        tier_code = "TIER_1_BE"
        label = "BE Locked"
        be_buf = spread_price + (be_offset_r * sl_dist)
        raw_sl = entry_p + be_buf if is_buy else entry_p - be_buf
    else:
        return None, "TIER_0", "Initial SL"

    return raw_sl, tier_code, label


def ladder_leg_lots(
    initial_lots: float,
    remaining_lots: float,
    n_targets: int,
    volume_min: float = 0.01,
    volume_step: float = 0.01,
) -> float:
    """Lots to bank at one intermediate swing target (equal parts, last part rides to the final target).

    Returns 0.0 when the position is too small to split: the stop then ratchets without a partial close.
    """
    step = max(1e-9, float(volume_step))
    vmin = float(volume_min)
    leg = math.floor(float(initial_lots) / max(1, int(n_targets)) / step + 1e-9) * step
    leg = max(vmin, leg)
    if float(remaining_lots) - leg < vmin - 1e-9:
        return 0.0
    return round(leg, 4)


def ladder_floor_sl(state: PositionState, params: ExitProfileConfig, spread_price: float = 0.0) -> Optional[float]:
    """Stop level owed after `targets_hit` swing targets: break-even after the first, then one target behind."""
    hit = int(state.targets_hit or 0)
    if hit <= 0 or not state.targets:
        return None
    if hit >= 2:
        return float(state.targets[min(hit, len(state.targets)) - 2])
    be_buf = float(spread_price) + float(params.be_offset_r) * abs(state.entry_price - state.initial_sl)
    return state.entry_price + be_buf if (state.direction or "").upper() == "BUY" else state.entry_price - be_buf


def next_ladder_target_reached(state: PositionState, best_price: float) -> bool:
    """True when `best_price` has reached the next unfilled swing target."""
    if state.targets_hit >= len(state.targets):
        return False
    tgt = float(state.targets[state.targets_hit])
    return best_price >= tgt if (state.direction or "").upper() == "BUY" else 0.0 < best_price <= tgt


def _latest_atr(bars: Optional[pd.DataFrame], period: int) -> float:
    if bars is None or len(bars) < max(2, period):
        return 0.0
    try:
        series = calc_atr(bars, period).dropna()
        if len(series) == 0:
            return 0.0
        val = float(series.iloc[-1])
        return val if (math.isfinite(val) and val > 0.0) else 0.0
    except Exception:
        return 0.0


def _compute_swing_pivot_candidate(
    is_buy: bool,
    bars: Optional[pd.DataFrame],
    left: int = 3,
    right: int = 3,
    atr_buffer: float = 0.15,
) -> Optional[float]:
    if bars is None or len(bars) < max(20, left + right + 5):
        return None
    try:
        atr_val = _latest_atr(bars, 14)
        offset = max(0.0, float(atr_buffer)) * max(0.0, atr_val)
        if is_buy:
            pivots = swing_lows(bars, left=left, right=right).dropna()
            if len(pivots) == 0:
                return None
            return float(pivots.iloc[-1]) - offset
        pivots = swing_highs(bars, left=left, right=right).dropna()
        if len(pivots) == 0:
            return None
        return float(pivots.iloc[-1]) + offset
    except Exception:
        return None


def _pick_more_favorable(is_buy: bool, a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b) if is_buy else min(a, b)


def compute_next_sl_detail(
    position_state: PositionState,
    bars: Optional[pd.DataFrame],
    params: Optional[ExitProfileConfig] = None,
    *,
    current_price: Optional[float] = None,
    spread_price: float = 0.0,
    digits: int = 2,
    min_stop_dist: float = 0.0,
) -> Tuple[Optional[float], str, str]:
    """Pure exit-profile stop calculator returning `(new_sl_or_None, tier_code, label)`.

    Does NOT mutate `position_state`. Every candidate passes through `enforce_monotonic_sl`
    so the returned SL strictly moves in the trade's favour and never crosses `current_price`.
    """
    cfg = params if isinstance(params, ExitProfileConfig) else ExitProfileConfig.from_dict(params)
    entry_p = float(position_state.entry_price or 0.0)
    init_sl = float(position_state.initial_sl or 0.0)
    cur_sl = float(position_state.current_sl or 0.0)
    sl_dist = abs(entry_p - init_sl)
    if entry_p <= 0.0 or init_sl <= 0.0 or sl_dist <= 0.0:
        return None, "TIER_0", "NO SL"

    is_buy = (position_state.direction or "").upper() == "BUY"
    px = float(current_price) if current_price is not None else (
        float(bars["close"].iloc[-1]) if (bars is not None and not bars.empty and "close" in bars.columns) else 0.0
    )
    peak_r = float(position_state.peak_r or 0.0)
    mode = cfg.trail_mode

    # 1. HWM_TIERS mode: 4-tier HWM ladder pre-TP1 + M15 swing pivot runner trail post-TP1
    if mode == "HWM_TIERS":
        if position_state.tp1_hit:
            runner_raw = _compute_swing_pivot_candidate(
                is_buy=is_buy,
                bars=bars,
                left=cfg.swing_left,
                right=cfg.swing_right,
                atr_buffer=cfg.swing_atr_buffer,
            )
            upgraded = enforce_monotonic_sl(
                position_state.direction, cur_sl, runner_raw, px, digits=digits, min_stop_dist=min_stop_dist
            )
            label = f"{cfg.partial_pct_at_tp1}% BANKED · TRAILING" if cfg.partial_pct_at_tp1 > 0 else "RUNNER TRAILING"
            return upgraded, "TIER_4_RUNNER_TRAIL", label

        raw_hwm, tier_code, label = _compute_hwm_raw_candidate(
            direction=position_state.direction,
            entry_p=entry_p,
            initial_sl=init_sl,
            peak_r=peak_r,
            spread_price=spread_price,
            tp1_p=float(position_state.tp1 or 0.0),
            be_trigger_r=float(cfg.be_trigger_r),
            be_offset_r=float(cfg.be_offset_r),
        )
        upgraded = enforce_monotonic_sl(
            position_state.direction, cur_sl, raw_hwm, px, digits=digits, min_stop_dist=min_stop_dist
        )
        return upgraded, tier_code, label

    # Base optional BE floor for non-HWM modes
    be_cand: Optional[float] = None
    tier_code = position_state.tier_code or "TIER_0"
    label = "Initial SL"
    if cfg.be_trigger_r > 0.0 and peak_r >= cfg.be_trigger_r:
        be_buf = spread_price + (cfg.be_offset_r * sl_dist)
        be_cand = (entry_p + be_buf) if is_buy else (entry_p - be_buf)
        tier_code = "TIER_1_BE"
        label = "BE Locked"

    # 2. NONE mode: optional BE only
    if mode == "NONE":
        upgraded = enforce_monotonic_sl(
            position_state.direction, cur_sl, be_cand, px, digits=digits, min_stop_dist=min_stop_dist
        )
        return upgraded, tier_code, label

    # 3. ATR_CHANDELIER mode: k * ATR from highest high (BUY) or lowest low (SELL)
    if mode == "ATR_CHANDELIER":
        trail_cand: Optional[float] = None
        atr_val = _latest_atr(bars, cfg.chandelier_atr_period)
        if atr_val > 0.0:
            if is_buy:
                hh = float(position_state.highest_high or 0.0)
                if hh <= 0.0:
                    hh = max(entry_p, px) if px > 0.0 else entry_p
                trail_cand = hh - (float(cfg.chandelier_atr_mult) * atr_val)
            else:
                ll = float(position_state.lowest_low or 0.0)
                if ll <= 0.0:
                    ll = min(entry_p, px) if px > 0.0 else entry_p
                trail_cand = ll + (float(cfg.chandelier_atr_mult) * atr_val)
        best = _pick_more_favorable(is_buy, be_cand, trail_cand)
        upgraded = enforce_monotonic_sl(
            position_state.direction, cur_sl, best, px, digits=digits, min_stop_dist=min_stop_dist
        )
        if upgraded is not None and (be_cand is None or best == trail_cand):
            tier_code = "TRAIL_ATR_CHANDELIER"
            label = f"Chandelier {cfg.chandelier_atr_mult:.1f}x ATR"
        return upgraded, tier_code, label

    # 4. SWING_PIVOT mode: confirmed fractal pivot +/- swing_atr_buffer * ATR
    if mode == "SWING_PIVOT":
        pivot_cand = _compute_swing_pivot_candidate(
            is_buy=is_buy,
            bars=bars,
            left=cfg.swing_left,
            right=cfg.swing_right,
            atr_buffer=cfg.swing_atr_buffer,
        )
        best = _pick_more_favorable(is_buy, be_cand, pivot_cand)
        upgraded = enforce_monotonic_sl(
            position_state.direction, cur_sl, best, px, digits=digits, min_stop_dist=min_stop_dist
        )
        if upgraded is not None and (be_cand is None or best == pivot_cand):
            tier_code = "TRAIL_SWING_PIVOT"
            label = "Swing Pivot Trail"
        return upgraded, tier_code, label

    # 5. PARABOLIC_STEP mode: Wilder SAR step ratchet (SAR_new = SAR + AF * (EP - SAR))
    if mode == "PARABOLIC_STEP":
        prev_sar = float(position_state.parabolic_sar or 0.0)
        if prev_sar <= 0.0:
            prev_sar = cur_sl if cur_sl > 0.0 else init_sl
        af = float(position_state.parabolic_af or 0.0)
        if af <= 0.0:
            af = float(cfg.parabolic_step)
        af = min(float(cfg.parabolic_max), max(0.001, af))

        if is_buy:
            ep = float(position_state.highest_high or 0.0)
            if ep <= 0.0:
                ep = max(entry_p, px) if px > 0.0 else entry_p
            sar_cand = prev_sar + af * (ep - prev_sar) if ep > prev_sar else None
        else:
            ep = float(position_state.lowest_low or 0.0)
            if ep <= 0.0:
                ep = min(entry_p, px) if px > 0.0 else entry_p
            sar_cand = prev_sar + af * (ep - prev_sar) if ep < prev_sar else None

        best = _pick_more_favorable(is_buy, be_cand, sar_cand)
        upgraded = enforce_monotonic_sl(
            position_state.direction, cur_sl, best, px, digits=digits, min_stop_dist=min_stop_dist
        )
        if upgraded is not None and (be_cand is None or best == sar_cand):
            tier_code = "TRAIL_PARABOLIC_STEP"
            label = f"Parabolic Step (AF={af:.2f})"
        return upgraded, tier_code, label

    return None, tier_code, label


def next_sl(
    position_state: PositionState,
    bars: Optional[pd.DataFrame],
    params: Optional[ExitProfileConfig] = None,
    *,
    current_price: Optional[float] = None,
    spread_price: float = 0.0,
    digits: int = 2,
    min_stop_dist: float = 0.0,
) -> Optional[float]:
    """Pure exit-profile function required by Plan Section 4.5.

    Returns the new stop-loss price if it strictly improves on `position_state.current_sl`
    without crossing `current_price`, otherwise `None`.
    """
    sl_val, _, _ = compute_next_sl_detail(
        position_state=position_state,
        bars=bars,
        params=params,
        current_price=current_price,
        spread_price=spread_price,
        digits=digits,
        min_stop_dist=min_stop_dist,
    )
    return sl_val


def evaluate_weekend_or_stale_swing(
    mode: str,
    opened_at_utc: Optional[datetime],
    current_r: float,
    now_dt: Optional[datetime],
    is_24_7: bool = False,
) -> Tuple[bool, str, str]:
    """Shared 24h stale-swing & Wednesday 20:30 UTC pre-triple-swap rule."""
    if (mode or "").upper() != "SWING" or now_dt is None:
        return False, "NONE", "OK"

    now = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=timezone.utc)

    if opened_at_utc is not None:
        opened = opened_at_utc if opened_at_utc.tzinfo is not None else opened_at_utc.replace(tzinfo=timezone.utc)
        age_hours = (now - opened).total_seconds() / 3600.0
        if age_hours > 24.0 and current_r < 0.75:
            return True, "CLOSE", "STALE_SWING_24H_TIME_STOP"

    if (not is_24_7) and now.weekday() == 2 and (now.hour > 20 or (now.hour == 20 and now.minute >= 30)):
        if current_r < 1.00:
            if current_r >= 0.55:
                return True, "LOCK_050R", "PRE_TRIPLE_SWAP_LOCK_050R"
            return True, "CLOSE", "PRE_TRIPLE_SWAP_EXIT"

    return False, "NONE", "OK"


def step_exit_profile(
    state: PositionState,
    bar: Dict[str, Any],
    bars_history: Optional[pd.DataFrame],
    params: Optional[ExitProfileConfig] = None,
    *,
    spread_price: float = 0.0,
    digits: int = 2,
    volume_min: float = 0.01,
    volume_step: float = 0.01,
    min_stop_dist: float = 0.0,
    bar_time_utc: Optional[datetime] = None,
) -> ExitStepResult:
    """Single-bar exit evaluator shared verbatim between `StrategyBacktester` and `PositionManager`.

    Mutates `state` in place (updating peak_r, mfe_r, mae_r, highest_high, lowest_low,
    bars_held, current_sl, lots, tp1_hit, be_locked, parabolic_af/sar) and returns an
    `ExitStepResult`.
    """
    cfg = params if isinstance(params, ExitProfileConfig) else ExitProfileConfig.from_dict(params)
    is_buy = (state.direction or "").upper() == "BUY"

    bar_high = float(bar["high"])
    bar_low = float(bar["low"])
    bar_close = float(bar["close"])

    entry_p = float(state.entry_price)
    init_sl = float(state.initial_sl)
    cur_sl = float(state.current_sl)
    init_risk = abs(entry_p - init_sl)

    state.bars_held += 1

    # Update favorable/adverse extremes strictly from current bar
    made_new_extreme = False
    if is_buy:
        prev_hh = state.highest_high if state.highest_high > 0.0 else entry_p
        if bar_high > prev_hh:
            state.highest_high = bar_high
            made_new_extreme = True
        elif state.highest_high <= 0.0:
            state.highest_high = max(entry_p, bar_high)
        if state.lowest_low <= 0.0 or bar_low < state.lowest_low:
            state.lowest_low = bar_low
    else:
        prev_ll = state.lowest_low if state.lowest_low > 0.0 else entry_p
        if bar_low < prev_ll:
            state.lowest_low = bar_low
            made_new_extreme = True
        elif state.lowest_low <= 0.0:
            state.lowest_low = min(entry_p, bar_low)
        if state.highest_high <= 0.0 or bar_high > state.highest_high:
            state.highest_high = bar_high

    if init_risk > 0.0:
        fav_move = (bar_high - entry_p) if is_buy else (entry_p - bar_low)
        adv_move = (entry_p - bar_low) if is_buy else (bar_high - entry_p)
        bar_mfe_r = max(0.0, fav_move / init_risk)
        bar_mae_r = max(0.0, adv_move / init_risk)
        state.mfe_r = round(max(float(state.mfe_r), bar_mfe_r), 2)
        state.mae_r = round(max(float(state.mae_r), bar_mae_r), 2)
        state.peak_r = max(float(state.peak_r), bar_mfe_r)
        current_r = ((bar_close - entry_p) if is_buy else (entry_p - bar_close)) / init_risk
    else:
        current_r = 0.0

    # Initialize / accelerate Parabolic SAR state cleanly
    if cfg.trail_mode == "PARABOLIC_STEP":
        if state.parabolic_sar <= 0.0:
            state.parabolic_sar = cur_sl if cur_sl > 0.0 else init_sl
        if state.parabolic_af <= 0.0:
            state.parabolic_af = float(cfg.parabolic_step)
        elif made_new_extreme:
            state.parabolic_af = min(float(cfg.parabolic_max), state.parabolic_af + float(cfg.parabolic_step))

    res = ExitStepResult(
        new_sl=cur_sl,
        tier_code=state.tier_code,
        sl_floor_label="Initial SL",
    )

    # 1. Conservative SL hit check BEFORE any intrabar SL upgrade
    if cur_sl > 0.0 and ((is_buy and bar_low <= cur_sl) or ((not is_buy) and bar_high >= cur_sl)):
        res.sl_hit = True
        res.exit_price = cur_sl
        if state.tp1_hit:
            res.exit_reason = "TRAIL_SL"
        elif state.be_locked:
            res.exit_reason = "BE_SL_HIT"
        else:
            res.exit_reason = "SL_HIT"
        res.closed_lots = float(state.lots)
        return res

    # 2. Pre-TP1 Stop Management via shared compute_next_sl_detail()
    reached_tp1 = state.tp1 > 0.0 and ((is_buy and bar_high >= state.tp1) or ((not is_buy) and bar_low <= state.tp1))

    if not state.tp1_hit:
        cand_sl, tier_code, label = compute_next_sl_detail(
            position_state=state,
            bars=bars_history,
            params=cfg,
            current_price=bar_close,
            spread_price=spread_price,
            digits=digits,
            min_stop_dist=min_stop_dist,
        )
        res.tier_code = tier_code
        res.sl_floor_label = label
        state.tier_code = tier_code

        # In HWM_TIERS, when TP1 is hit on this bar, TP1 partial/micro lock handles the SL transition
        allow_pre_tp1_upgrade = (not reached_tp1) if cfg.trail_mode == "HWM_TIERS" else True
        if cand_sl is not None and allow_pre_tp1_upgrade:
            cur_sl = cand_sl
            state.current_sl = cur_sl
            if cfg.trail_mode == "PARABOLIC_STEP":
                state.parabolic_sar = cur_sl
            if tier_code != "TIER_0":
                state.be_locked = True
            res.new_sl = cur_sl
            res.sl_changed = True

    # 3. Time-stop (bars) & Weekend / Wednesday Pre-Triple-Swap Exit
    if cfg.time_stop_bars > 0 and state.bars_held >= cfg.time_stop_bars and not state.tp1_hit:
        res.time_stop_hit = True
        res.exit_price = round(bar_close, digits)
        res.exit_reason = "TIME_STOP_BARS"
        res.closed_lots = float(state.lots)
        return res

    if cfg.weekend_triple_swap_exit and bar_time_utc is not None:
        ts_hit, ts_action, ts_reason = evaluate_weekend_or_stale_swing(
            mode=state.mode,
            opened_at_utc=state.opened_at_utc,
            current_r=current_r,
            now_dt=bar_time_utc,
            is_24_7=state.is_24_7,
        )
        if ts_hit:
            if ts_action == "CLOSE":
                res.time_stop_hit = True
                res.exit_price = round(bar_close, digits)
                res.exit_reason = ts_reason
                res.closed_lots = float(state.lots)
                return res
            if ts_action == "LOCK_050R" and init_risk > 0.0:
                lock_raw = (entry_p + 0.50 * init_risk) if is_buy else (entry_p - 0.50 * init_risk)
                lock_sl = enforce_monotonic_sl(
                    state.direction, cur_sl, lock_raw, bar_close, digits=digits, min_stop_dist=min_stop_dist
                )
                if lock_sl is not None:
                    cur_sl = lock_sl
                    state.current_sl = cur_sl
                    state.be_locked = True
                    res.new_sl = cur_sl
                    res.sl_changed = True
                    res.tier_code = ts_reason
                    res.sl_floor_label = "+0.50R Swap Lock"

    # 4a. Swing-ladder scale-out: bank a part at every swing target reached, then ratchet the stop behind it
    if state.targets:
        hits_before = int(state.targets_hit)
        while next_ladder_target_reached(state, bar_high if is_buy else bar_low):
            tgt = float(state.targets[state.targets_hit])
            state.targets_hit += 1
            state.tp1_hit = True
            state.be_locked = True
            if state.targets_hit >= len(state.targets):
                res.tp2_hit = True
                res.exit_price = tgt
                res.exit_reason = "TP_HIT"
                res.closed_lots = float(state.lots)
                res.tier_code = f"LADDER_T{state.targets_hit}"
                return res
            leg = ladder_leg_lots(state.initial_lots, state.lots, len(state.targets), volume_min, volume_step)
            if leg > 0:
                res.partial_fills.append((leg, tgt))
                res.tp1_partial = True
                res.partial_lots = round(res.partial_lots + leg, 4)
                state.lots = round(float(state.lots) - leg, 4)
        floor_raw = ladder_floor_sl(state, cfg, spread_price)
        if floor_raw is not None:
            res.tier_code = f"LADDER_T{state.targets_hit}"
            res.sl_floor_label = f"Target {state.targets_hit}/{len(state.targets)} hit"
            floor_sl = enforce_monotonic_sl(
                state.direction, cur_sl, floor_raw, bar_close, digits=digits, min_stop_dist=min_stop_dist
            )
            if floor_sl is not None:
                cur_sl = floor_sl
                state.current_sl = cur_sl
                res.new_sl = cur_sl
                res.sl_changed = True
            elif state.targets_hit > hits_before and (
                (is_buy and floor_raw > cur_sl and bar_close <= floor_raw)
                or ((not is_buy) and floor_raw < cur_sl and bar_close >= floor_raw)
            ):
                # Price reached the target and closed back through the ratcheted stop inside the same bar
                res.sl_hit = True
                res.exit_price = round(floor_raw, digits)
                res.exit_reason = "TRAIL_SL"
                res.closed_lots = float(state.lots)
                return res

    # 4b. TP1 Scale-Out (0% / 50% / 70%) or Micro-Lot +0.75R Lock
    is_micro = float(state.lots) < (2.0 * float(volume_min))
    if (not state.targets) and reached_tp1 and not state.tp1_hit:
        state.tp1_hit = True
        state.be_locked = True
        pct = int(cfg.partial_pct_at_tp1)
        if pct <= 0 or is_micro:
            tp1_r = (abs(state.tp1 - entry_p) / init_risk) if init_risk > 0.0 else 1.5
            lock_mult = 0.75 if tp1_r >= 1.0 else max(0.35 * tp1_r, 0.15)
            lock_raw = (entry_p + lock_mult * init_risk) if is_buy else (entry_p - lock_mult * init_risk)
            lock_sl = enforce_monotonic_sl(
                state.direction, cur_sl, lock_raw, bar_close, digits=digits, min_stop_dist=min_stop_dist
            )
            if lock_sl is not None:
                cur_sl = lock_sl
                state.current_sl = cur_sl
                res.new_sl = cur_sl
                res.sl_changed = True
                res.sl_floor_label = "+0.75R Micro Lock"
        else:
            target_close = round(round((float(state.lots) * (pct / 100.0)) / volume_step) * volume_step, 4)
            rem_vol = round(float(state.lots) - target_close, 4)
            if rem_vol < volume_min:
                target_close = round(float(state.lots) - volume_min, 4)
            if target_close >= volume_min:
                res.tp1_partial = True
                res.partial_lots = target_close
                state.lots = round(float(state.lots) - target_close, 4)

            be_raw = (
                entry_p + spread_price + cfg.be_offset_r * init_risk
                if is_buy
                else entry_p - spread_price - cfg.be_offset_r * init_risk
            )
            be_sl = enforce_monotonic_sl(
                state.direction, cur_sl, be_raw, bar_close, digits=digits, min_stop_dist=min_stop_dist
            )
            if be_sl is not None:
                cur_sl = be_sl
                state.current_sl = cur_sl
                res.new_sl = cur_sl
                res.sl_changed = True
            res.sl_floor_label = f"{pct}% BANKED · TRAILING"

    # 5. Post-TP1 Runner Trail via shared compute_next_sl_detail()
    if state.tp1_hit:
        runner_sl, runner_tier, runner_label = compute_next_sl_detail(
            position_state=state,
            bars=bars_history,
            params=cfg,
            current_price=bar_close,
            spread_price=spread_price,
            digits=digits,
            min_stop_dist=min_stop_dist,
        )
        if runner_sl is not None:
            cur_sl = runner_sl
            state.current_sl = cur_sl
            if cfg.trail_mode == "PARABOLIC_STEP":
                state.parabolic_sar = cur_sl
            res.new_sl = cur_sl
            res.sl_changed = True
            res.tier_code = runner_tier
            res.sl_floor_label = runner_label

    # 6. TP2 Hit Check (ladder positions exit at their last target in step 4a)
    if (not state.targets) and state.tp1_hit and state.tp2 > 0.0:
        if (is_buy and bar_high >= state.tp2) or ((not is_buy) and bar_low <= state.tp2):
            res.tp2_hit = True
            res.exit_price = float(state.tp2)
            res.exit_reason = "TP_HIT"
            res.closed_lots = float(state.lots)
            return res

    return res
