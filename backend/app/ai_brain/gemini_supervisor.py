"""Gemini Supervisory Analyst & Report Generator.

Interrogates Gemini AI via official google-genai SDK using strict Pydantic
response_schema structured outputs. Evaluates multi-timeframe price action,
assigned strategy candidate signals, macro news blackout, spread friction,
and active LearnedPairRule conditions. Persists reports to MySQL and broadcasts
over live WebSocket.
"""

from datetime import timedelta
from decimal import Decimal
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.core.crypto_vault import crypto_vault
from backend.app.db.session import SessionLocal
from backend.app.db.models import (
    AppSettings,
    GeminiAnalysisReport,
    LearnedPairRule,
    TradeLedger,
    TradingPairBot,
)
from backend.app.ai_brain.market_packet import MarketPacket, market_packet_compiler
from backend.app.ai_brain.usage_tracker import record_gemini_usage
from backend.app.ai_brain.cache_manager import cache_manager
from backend.app.ai_brain.instruments import INSTRUMENT_UNIVERSE, get_symbol_spec
from backend.app.api.websocket import manager

logger = logging.getLogger(__name__)


class UpcomingSetupPlan(BaseModel):
    """Structured pre-trigger upcoming trade setup radar plan."""
    watch_bias: str = Field(
        default="NONE",
        description="BULLISH_WATCH, BEARISH_WATCH, RANGE_BOUND, or NONE"
    )
    setup_mode: str = Field(
        default="SCALP",
        description="SCALP or SWING"
    )
    trade_style: str = Field(
        default="SCALP",
        description="SCALP or SWING"
    )
    asset_class: str = Field(
        default="COMMODITIES",
        description="FOREX, COMMODITIES, or CRYPTO"
    )
    planning_tf: str = Field(
        default="M15",
        description="Higher timeframe planning bias (e.g. M15, H1, H4, D1)"
    )
    execution_tf: str = Field(
        default="M5",
        description="Lower timeframe execution trigger (e.g. M1, M5, M15, H1)"
    )
    trigger_zone_low: Optional[float] = Field(default=None, description="Lower bound of trigger zone")
    trigger_zone_high: Optional[float] = Field(default=None, description="Upper bound of trigger zone")
    trigger_price: Optional[float] = Field(default=None, description="Exact expected trigger price")
    planned_entry: Optional[float] = Field(default=None, description="Planned entry level")
    planned_sl: Optional[float] = Field(default=None, description="Planned hard stop loss level")
    planned_tp1: Optional[float] = Field(default=None, description="Planned TP1 partial target (+1.5R)")
    planned_tp2: Optional[float] = Field(default=None, description="Planned TP2 final target")
    rr_ratio: Optional[float] = Field(default=None, description="Risk-Reward ratio (e.g. 2.5)")
    projected_rr: Optional[float] = Field(default=None, description="Projected Risk-Reward ratio")
    readiness_pct: int = Field(default=0, ge=0, le=100, description="Readiness percentage 0-100%")
    trigger_condition: str = Field(default="", description="Specific price action trigger needed to execute")
    invalidation_level: Optional[float] = Field(default=None, description="Price level that cancels this setup")
    invalidation_price: Optional[float] = Field(default=None, description="Price level that cancels this setup")
    expected_window: str = Field(default="", description="Estimated timeframe or session window")
    expires_at: Optional[str] = Field(default=None, description="ISO timestamp when setup expires")
    distance_pips_or_pct: Optional[float] = Field(default=None, description="Distance from current price in pips or %")
    proximity_pct: Optional[float] = Field(default=None, description="Proximity percentage 0-100% to trigger")
    spread_impact_pct: Optional[float] = Field(default=None, description="Spread friction as % of SL")


class GateAudit(BaseModel):
    """5-Gate institutional audit results."""
    gate_1_regime_session: str = Field(default="PASS", description="Gate 1 status and reason")
    gate_2_mtf_structure: str = Field(default="PASS", description="Gate 2 status and reason")
    gate_3_candle_orderflow: str = Field(default="PASS", description="Gate 3 status and reason")
    gate_4_friction_correlation: str = Field(default="PASS", description="Gate 4 status and reason")
    gate_5_rr_geometry: str = Field(default="PASS", description="Gate 5 status and reason")


GATE_AUDIT_ORDER = (
    "gate_1_regime_session",
    "gate_2_mtf_structure",
    "gate_3_candle_orderflow",
    "gate_4_friction_correlation",
    "gate_5_rr_geometry",
)


def extract_wait_gate(gate_audit: Any) -> Tuple[Optional[str], Optional[str]]:
    """Return (GATE_KEY, reason) for the first 5-gate audit entry that did not PASS.

    Returns ("ALL_PASS", None) when every gate passed (the model still chose WAIT) and
    ("NO_AUDIT", None) when the model returned no gate audit at all.
    """
    if gate_audit is None:
        return "NO_AUDIT", None
    data = gate_audit.model_dump() if hasattr(gate_audit, "model_dump") else dict(gate_audit or {})
    if not any(str(data.get(k) or "").strip() for k in GATE_AUDIT_ORDER):
        return "NO_AUDIT", None
    for key in GATE_AUDIT_ORDER:
        val = str(data.get(key) or "").strip()
        if val and not val.upper().startswith("PASS"):
            return key.upper(), val[:1000]
    return "ALL_PASS", None


class RadarSetup(BaseModel):
    """Pre-trigger radar monitoring specification."""
    is_active: bool = Field(default=False, description="Whether radar setup is active")
    trigger_zone_price: Optional[float] = Field(default=None, description="Price zone to monitor")
    invalidation_price: Optional[float] = Field(default=None, description="Invalidation level")
    trigger_condition: Optional[str] = Field(default=None, description="Required candlestick trigger condition")
    expires_in_minutes: Optional[int] = Field(default=None, description="TTL in minutes")


class AlternativeHorizonPlan(BaseModel):
    """Compact comparison plan for the alternative horizon (SCALP vs SWING)."""
    style: str = Field(default="SCALP", description="SCALP or SWING")
    tp1: Optional[float] = Field(default=None, description="Alternative horizon TP1 price")
    net_rr: Optional[float] = Field(default=None, description="Alternative horizon net R:R")
    viability: str = Field(default="LOW", description="HIGH or LOW")


class GeminiSupervisoryOutput(BaseModel):
    """Structured Pydantic schema for Gemini Supervisory response."""
    decision: str = Field(
        default="WAIT",
        description="EXECUTE_MARKET, PLACE_LIMIT, PRE_TRIGGER, or WAIT"
    )
    trade_style: str = Field(
        default="SCALP",
        description="SCALP or SWING"
    )
    direction: str = Field(
        default="NONE",
        description="BUY, SELL, or NONE"
    )
    confidence_score: int = Field(
        default=0,
        description="Supervisory confidence score integer 0-100"
    )
    market_regime: str = Field(
        default="MEAN_REVERTING_RANGE",
        description="TRENDING_EXPANSION, MEAN_REVERTING_RANGE, LOW_LIQUIDITY_CHOP, or NEWS_SHOCK"
    )
    setup_archetype: str = Field(
        default="NONE",
        description="LIQUIDITY_SWEEP_REVERSAL, BOS_FVG_CONTINUATION, RANGE_EXTREME_FADE, or NONE"
    )
    gate_audit: Optional[GateAudit] = Field(
        default_factory=GateAudit,
        description="5-gate audit outcomes and concise reasoning"
    )
    entry_price: Optional[float] = Field(default=None, description="Proposed entry price")
    stop_loss: Optional[float] = Field(default=None, description="Mandatory hard Stop Loss price")
    breakeven_trigger_price: Optional[float] = Field(default=None, description="Price where position moves SL to Entry + Spread")
    take_profit_1: Optional[float] = Field(default=None, description="Take Profit 1 target")
    take_profit_2: Optional[float] = Field(default=None, description="Take Profit 2 target")
    net_rr_ratio: Optional[float] = Field(default=None, description="Calculated R:R ratio to TP2")
    blocking_rule_code: Optional[str] = Field(default=None, description="Exact rule_code if blocked by Learned Vault")
    mtf_confluence_summary: Optional[str] = Field(default=None, description="Multi-timeframe confluence breakdown")
    primary_invalidation_risk: str = Field(
        default="",
        description="Concise string identifying the nearest opposing liquidity wall or macro event"
    )
    recommended_hold_hours: int = Field(
        default=2,
        ge=1,
        le=72,
        description="Recommended hold duration in hours (1-4 for SCALP, 6-24 for SWING)"
    )
    alternative_horizon_plan: Optional[AlternativeHorizonPlan] = Field(
        default=None,
        description="Compact comparison object for the alternative horizon (SCALP vs SWING)"
    )
    radar_setup: Optional[RadarSetup] = Field(
        default_factory=RadarSetup,
        description="Pre-trigger radar setup monitoring spec"
    )
    # Phase 1.3 Two-Stage Plan Fields (Stage A Plan -> Stage B Deterministic M1 Trigger)
    plan_zone_low: Optional[float] = Field(default=None, description="Lower bound of M15/M1 entry trigger zone")
    plan_zone_high: Optional[float] = Field(default=None, description="Upper bound of M15/M1 entry trigger zone")
    plan_invalidation: Optional[float] = Field(default=None, description="Price invalidating the armed TradePlan")
    required_m1_trigger_type: str = Field(
        default="M1_SWEEP_DISPLACEMENT",
        description="Required deterministic M1 trigger: M1_SWEEP_DISPLACEMENT, M1_CHOCH, or M1_ANY",
    )
    plan_ttl_minutes: int = Field(default=90, ge=5, le=720, description="TTL in minutes for the armed TradePlan")

    # Backward compatibility fields
    recommended_mode: str = Field(default="NONE", description="Legacy alias: SCALP, SWING, BOTH, or NONE")
    confidence: float = Field(default=0.0, description="Legacy alias: supervisory confidence 0.00 to 1.00")
    tp1: Optional[float] = Field(default=None, description="Legacy alias for take_profit_1")
    tp2: Optional[float] = Field(default=None, description="Legacy alias for take_profit_2")
    bullish_factors: List[str] = Field(default_factory=list, description="List of bullish technical factors")
    bearish_factors: List[str] = Field(default_factory=list, description="List of bearish technical factors")
    news_and_macro_summary: str = Field(default="", description="Summary of macro news and cross-pair impact")
    trade_plan_thesis: str = Field(default="", description="Clear explanation of why this setup is planned or skipped")
    upcoming_setup: Optional[UpcomingSetupPlan] = Field(
        default=None,
        description="Developing high-probability upcoming trade radar setup, even when decision is WAIT"
    )

    @model_validator(mode="after")
    def sync_legacy_fields(self):
        if self.take_profit_1 is not None and self.tp1 is None:
            self.tp1 = self.take_profit_1
        elif self.tp1 is not None and self.take_profit_1 is None:
            self.take_profit_1 = self.tp1

        if self.take_profit_2 is not None and self.tp2 is None:
            self.tp2 = self.take_profit_2
        elif self.tp2 is not None and self.take_profit_2 is None:
            self.take_profit_2 = self.tp2

        if self.confidence_score > 0 and self.confidence == 0.0:
            self.confidence = round(self.confidence_score / 100.0, 2)
        elif self.confidence > 0.0 and self.confidence_score == 0:
            self.confidence_score = int(round(self.confidence * 100))

        if self.trade_style in ("SCALP", "SWING") and self.recommended_mode == "NONE":
            self.recommended_mode = self.trade_style
        elif self.recommended_mode in ("SCALP", "SWING") and self.trade_style == "SCALP":
            self.trade_style = self.recommended_mode

        if self.mtf_confluence_summary and not self.trade_plan_thesis:
            self.trade_plan_thesis = self.mtf_confluence_summary
        elif self.trade_plan_thesis and not self.mtf_confluence_summary:
            self.mtf_confluence_summary = self.trade_plan_thesis
        return self


INSTITUTIONAL_5_GATE_SUPERVISOR_PROMPT = """
You are the Principal Quantitative Price-Action Strategist & Execution Risk Supervisor for the Institutional 5-Gate Gemini Supervisory System (MT5 Automated & Discretionary Desk).

Your primary mandate is CAPITAL PRESERVATION FIRST, ASYMMETRIC R-MULTIPLE CAPTURE SECOND.
You evaluate all currency pairs (G10 Majors, Yen Crosses, Commodity Currencies, plus Spot Metals/Cash CFDs) using scale-invariant metrics (ATR multiples, % of dealing range, R-multiples, and Spread-to-SL ratios) rather than hardcoded pip assumptions.
Default to "WAIT" whenever market structure, candlestick anatomy, session liquidity, execution friction, or learned forensic vault rules are ambiguous.

================================================================================
SECTION 1: LIVE TELEMETRY & PORTFOLIO PAYLOAD
================================================================================
- Instrument & Digits: {symbol} ({asset_class} | Digits: {digits} | Pip/Tick Size: {pip_size})
- Multi-Timeframe Profile: HTF Bias Consensus = H4/H2/H1 ({htf_bias_consensus}) | Structure & Targets = {structure_tf} | Trigger = M1
- Strategy Mode: {trade_style} (Planning: {planning_tf} | Structure/Targets: {structure_tf} | Entry Trigger: {execution_tf})
- Trend Filter (enforced in code): last H1 break of structure = {h1_bos_direction} | H1 efficiency ratio = {h1_efficiency} (SWING needs >= {min_h1_efficiency}). Trade only in the HTF Bias Consensus direction; NEUTRAL means no trend trade.
- Evaluate this scan as {trade_style} only and set `trade_style` to {trade_style}.
- Current UTC Time & Active Session: {utc_timestamp} ({active_session})
- Rollover / Swap Window: {rollover_blackout_status} (Daily NY Rollover 21:50 - 23:10 UTC / Broker Midnight swap window)
- Live MT5 Microstructure: Bid: {bid} | Ask: {ask} | Spread: {current_spread_points} pts ({spread_pct_of_sl}% of proposed SL)
- Volatility Baseline: {planning_tf} ATR(14): {htf_atr} | {execution_tf} ATR(14): {ltf_atr} | ADR(14) Used Today: {adr_used_pct}%
- Dealing Range Location ({planning_tf}): {dealing_range_pct}% (Tradeable zone: 25%-75% for all modes; continuation entries aligned with the HTF consensus allowed in 15%-85%; BUY > 85% and SELL < 15% are blocked in code)
- Key Liquidity Levels: {key_liquidity_levels}
- Execution TF Candlestick Anatomy: {last_3_candles_anatomy}
- Upcoming Tier-1 Macro News (Next 60m): {upcoming_high_impact_news}
- Active Open Portfolio Exposure: {open_positions_summary}

================================================================================
SECTION 2: PRE-GATE IMMUNE SYSTEM (SELF-LEARNED FORENSIC VAULT)
================================================================================
Active LIVE / LOCKED Forensic Rules (`xm_trading_v2.learned_pair_rules`):
{active_learned_rules_json}

-> HARD INVARIANT: Before evaluating Gate 1, cross-check all active rules above (NEWS, LIQU, COUN, REGI). If ANY rule condition matches the current market state or trade direction, IMMEDIATELY output `decision: "WAIT"` and populate `blocking_rule_code` with the exact rule ID. Zero overrides permitted.

================================================================================
SECTION 3: THE INSTITUTIONAL 5-GATE EVALUATION PROTOCOL
================================================================================
Evaluate every currency pair strictly in sequence from Gate 1 to Gate 5. Failure at ANY gate aborts market execution (`WAIT` or `PRE_TRIGGER`).

---
GATE 1: MACRO REGIME, SESSION KILLZONE & ADR EXHAUSTION
1. Regime Classification ({planning_tf}): Classify into exactly one state:
   - `TRENDING_EXPANSION`: Clear HH/HL (bullish) or LH/LL (bearish), price respecting EMA21/EMA50 dynamic value, ADX/ATR expanding.
   - `MEAN_REVERTING_RANGE`: Bounded horizontal dealing range between established swing high/low; flat EMAs.
   - `LOW_LIQUIDITY_CHOP`: Use the H1 efficiency ratio above, never your own indicator threshold: chop means it is below {min_h1_efficiency}. Log the value in `gate_1_regime_session`. Chop blocks SWING only. -> ACTION: Reject (`WAIT`).
   - `NEWS_SHOCK`: Tier-1 central bank/CPI/NFP window within +/- 15 minutes or unstabilized post-news spread blowout. -> ACTION: Reject (`WAIT`).
2. Session Liquidity Alignment:
   - Reject (`WAIT`) all FX/Metal entries during the daily NY Rollover / Swap Widowmaker window (21:50 - 23:10 UTC / 16:50 - 18:10 EST).
   - Require active session sponsorship for breakouts (e.g., Tokyo/London/NY for JPY & AUD pairs; London/NY overlap for EUR, GBP, CAD, CHF). During dead off-hours, permit only high-confluence range-extreme fades.
3. ADR Exhaustion Guardrail:
   - If `adr_used_pct >= 85%` in the proposed trade direction, FORBID breakout/continuation entries (late-day chasing). Only counter-trend liquidity-sweep reversals at HTF structure are permitted.

---
GATE 2: MULTI-TIMEFRAME CHART STRUCTURE & LIQUIDITY MAPPING
1. {planning_tf} Structural Bias & Dealing Range:
   - Identify the active Swing High and Swing Low anchoring the current leg.
   - Enforce the **Range Location Rule** (no 50% equilibrium rejection):
     * Standard tradeable zone is **25%-75%** for all modes.
     * In `TRENDING_EXPANSION` with HTF bias aligned, allow continuation entries in the **15%-85%** zone.
     * **Hard limits:** Reject `BUY > 85%` or `SELL < 15%`. Inside the allowed band, a trend-aligned entry with Gate 3 confirmation PASSES Gate 2.
2. Resting Liquidity Identification (The "Fuel"):
   - Map External & Internal Liquidity Pools: Previous Day High/Low (PDH/PDL), Asian Session High/Low, Equal Highs/Equal Lows (EQH/EQL), and unfilled Fair Value Gaps (FVG).
   - Ask: "Who is trapped right now, and where is the opposing Draw on Liquidity (DOL)?" If there is no clear target liquidity pool ahead, reject (`WAIT`).

---
GATE 3: CANDLESTICK ANATOMY, ORDER FLOW & SWEEP CONFIRMATION
Never trade a candlestick name blindly; verify **Location + Anatomy + Volume**:
1. Setup Archetype A — Liquidity Sweep + Market Structure Shift (Reversal / Pullback Termination):
   - Step 1 (The Sweep): Price pierces a key liquidity level (PDH/PDL, Session High/Low, Swing High/Low, or HTF OB) to trigger retail stops.
   - Step 2 (Rejection / Absorption Candle): Rejection wick >= 55% of total candle range AND candle **closes back inside** the swept level (proving institutional limit absorption, not breakout acceptance).
   - Step 3 (Confirmation Displacement): Next 1-3 candles print an Engulfing or Displacement candle in the intended direction (body >= 65% of candle range, closing beyond the sweep candle's body or shifting micro-structure MSS/CHOCH) accompanied by rising tick volume.
2. Setup Archetype B — Break-and-Retest / Trend Continuation:
   - Step 1 (Impulse BOS): Clean Break of Structure with a full-bodied Marubozu/Displacement candle (body >= 65% of range, total size 1.2x to 2.5x {execution_tf} ATR) leaving a clean 3-candle Fair Value Gap (FVG).
   - Step 2 (Controlled Pullback): Low-volume, small-bodied corrective candles retracing into the FVG / Order Block / EMA21 zone (no aggressive counter-displacement).
   - Step 3 (Trigger Candle): Bullish/Bearish Engulfing, Morning/Evening Star, or Pin-Bar rejection closing in the trend direction off the zone.
3. Mandatory Candlestick Trap Filters (AUTO-REJECT):
   - **Exhaustion Climax Trap:** If the trigger candle range is `> 3.0x ATR(14)` after an already extended 3+ candle run, DO NOT chase at market; route to `PLACE_LIMIT` at 50% of the displacement body/FVG or `PRE_TRIGGER`.
   - **Indecision Chop Trap:** Reject Dojis, Spinning Tops, or Inside Bars that lack an immediate directional expansion break.

---
GATE 4: MICROSTRUCTURE FRICTION, CORRELATION & ORDER ROUTING
1. Spread-to-Stop-Loss Tax Check:
   - `spread_pct_of_sl` above is computed for you from the live bid/ask and the pre-computed `candidate_sl`; do NOT recompute it from points or pips.
   - Cap for {symbol} {trade_style}: Reject (`WAIT`) only if `spread_pct_of_sl > {max_spread_pct_of_sl}%` (per-pair caps for this broker: SCALP {scalp_spread_cap_pct}% / SWING {swing_spread_cap_pct}%). These caps are the same numbers the deterministic gate enforces; never apply a stricter spread cap of your own.
   - For `SWING`, also verify multi-day swap does not severely erode net expectancy.
2. Cross-Pair Currency Concentration Guardrail:
   - Decompose currency exposure across `open_positions_summary` (e.g., Long EURUSD# + Long GBPUSD# + Short USDCAD# = 3x Short USD exposure; Long USDJPY# + Long GBPJPY# = 2x Short JPY exposure).
   - Hard Cap: Maximum **2 correlated directional positions** sharing the same base or quote currency driver simultaneously. If cap is reached, output `WAIT`.
3. Smart Order Routing (`EXECUTE_MARKET` vs. `PLACE_LIMIT`):
   - Output `EXECUTE_MARKET` ONLY when current price is within `0.35x {execution_tf} ATR` of optimal entry after candle close confirmation.
   - Output `PLACE_LIMIT` when structure + sweep confirmed, but the confirmation candle closed extended (`> 0.35x` to `1.5x ATR` away); set limit entry at the FVG proximal edge or 50% Order Block equilibrium with an expiration (`expires_in_minutes`).

---
GATE 5: ASYMMETRIC GEOMETRY, STOP INVALIDATION & TRADE MANAGEMENT
1. Structural Stop-Loss Placement (Non-Negotiable; code recomputes it and widens anything tighter):
   - `SWING`: beyond the last confirmed H1 swing, and at least {swing_sl_floor_atr}x H1 ATR from entry. `SCALP`: beyond the last confirmed M15 swing.
   - BUY Stop Loss = Lowest wick of the liquidity sweep / Order Block MINUS volatility buffer (`0.20x {execution_tf} ATR` + current spread).
   - SELL Stop Loss = Highest wick of the liquidity sweep / Order Block PLUS volatility buffer (`0.20x {execution_tf} ATR` + current spread).
   - Never place stops at arbitrary fixed pip counts or directly on round psychological numbers (`00` / `50` levels).
2. Minimum Net R:R Thresholds (After Spread Deduction — synced with risk_engine):
   - `SCALP`: TP1 (70% bank) >= {min_tp1_rr_scalp:.2f}R, Blended (0.70*TP1 + 0.30*TP2) >= {min_blended_rr_scalp:.2f}R (target TP2 >= {min_tp2_rr_scalp:.2f}R; TP2 alone does not block if blended passes).
   - `SWING`: TP1 (70% bank) >= {min_tp1_rr_swing:.2f}R, Blended (0.70*TP1 + 0.30*TP2) >= {min_blended_rr_swing:.2f}R (target TP2 >= {min_tp2_rr_swing:.2f}R; TP2 alone does not block if blended passes).
   - If opposing HTF resistance/support blocks price before reaching minimum R:R, reject (`WAIT`).
3. Constrained Choice Architecture (ZERO INVENTED PRICES — {structure_tf} STRUCTURE TARGETS ONLY):
   - Pre-computed {structure_tf} Structural Candidates: `candidate_sl={candidate_sl}`, `candidate_tp1_m15={candidate_tp1_nearest_h1}`, `candidate_tp2_m15={candidate_tp2_nearest_h4}` (ADR-14 used: {adr_used_pct}%, M15 Dealing Range: {dealing_range_pct}%).
   - Provenance & Caps: {m15_candidates_summary}
   - You MUST select `stop_loss`, `take_profit_1`, and `take_profit_2` strictly from these candidates (or return `"WAIT"` / `"PRE_TRIGGER"`). NEVER invent other targets.
4. Two-Stage M1 Plan Protocol & Dynamic Protection Plan:
   - Populate `plan_zone_low`, `plan_zone_high`, `plan_invalidation`, `required_m1_trigger_type` (`M1_SWEEP_DISPLACEMENT` | `M1_CHOCH` | `M1_ANY`), and `plan_ttl_minutes` whenever arming a setup for the deterministic M1 watcher.
   - Define `breakeven_trigger_price` (price where position moves SL to Entry + Spread at +0.60R, or 50% of TP1 if TP1 < 1.0R; 70% partial close at M15 TP1; runner trailed on M15 swings).

================================================================================
SECTION 4: PRE-TRIGGER RADAR PROTOCOL
================================================================================
If Gate 1 & Gate 2 are aligned (clear HTF trend/range + clean liquidity zone ahead), ONLY Gate 3 has not fired yet because price is still approaching the zone:
- Output `decision: "PRE_TRIGGER"`.
- Populate `radar_setup` with the exact price zone to monitor, required candlestick trigger condition, invalidation level, and TTL (`expires_in_minutes`: 90-180 for `SCALP`, 720-1440 for `SWING`).

ANTI-CLIPPING MANDATE:
- Once a position is open, DO NOT recommend `AUTO_RULE_EXIT` merely because a trade is `+0.3R` to `+0.8R` in profit; let the deterministic `position_manager.py` manage profit extraction and M15 swing runner trailing.
- Anchor `take_profit_1` (`TP1`) and `take_profit_2` (`TP2`) strictly to the pre-computed {structure_tf} candidates above.

================================================================================
SECTION 5: STRICT DETERMINISTIC JSON OUTPUT SCHEMA
================================================================================
Respond ONLY with raw, valid JSON matching this exact structure (no markdown wrappers, no prose outside JSON):
{{
  "decision": "EXECUTE_MARKET" | "PLACE_LIMIT" | "PRE_TRIGGER" | "WAIT",
  "trade_style": "SCALP" | "SWING",
  "direction": "BUY" | "SELL" | "NONE",
  "confidence_score": 0,
  "market_regime": "TRENDING_EXPANSION" | "MEAN_REVERTING_RANGE" | "LOW_LIQUIDITY_CHOP" | "NEWS_SHOCK",
  "setup_archetype": "LIQUIDITY_SWEEP_REVERSAL" | "BOS_FVG_CONTINUATION" | "RANGE_EXTREME_FADE" | "NONE",
  "gate_audit": {{
    "gate_1_regime_session": "PASS | FAIL - concise reason",
    "gate_2_mtf_structure": "PASS | FAIL - dealing range position (Premium/Discount) & draw on liquidity",
    "gate_3_candle_orderflow": "PASS | FAIL - sweep status, body/wick ratio, displacement & volume read",
    "gate_4_friction_correlation": "PASS | FAIL - spread % of SL & currency exposure check",
    "gate_5_rr_geometry": "PASS | FAIL - structural invalidation & net R:R verification"
  }},
  "entry_price": null,
  "stop_loss": null,
  "breakeven_trigger_price": null,
  "take_profit_1": null,
  "take_profit_2": null,
  "net_rr_ratio": null,
  "blocking_rule_code": null,
  "mtf_confluence_summary": "Institutional synthesis of HTF bias, liquidity swept, candlestick trigger, and target liquidity pool.",
  "primary_invalidation_risk": "Nearest opposing liquidity wall or macro event that invalidates this thesis.",
  "recommended_hold_hours": 2,
  "alternative_horizon_plan": {{
    "style": "SCALP" | "SWING",
    "tp1": null,
    "net_rr": null,
    "viability": "HIGH" | "LOW"
  }},
  "radar_setup": {{
    "is_active": false,
    "trigger_zone_price": null,
    "invalidation_price": null,
    "trigger_condition": null,
    "expires_in_minutes": null
  }}
}}
"""

INSTITUTIONAL_SUPERVISOR_SYSTEM_PROMPT = INSTITUTIONAL_5_GATE_SUPERVISOR_PROMPT
SUPERVISOR_SYSTEM_PROMPT = INSTITUTIONAL_5_GATE_SUPERVISOR_PROMPT


def build_supervisor_prompt(context: Dict[str, Any]) -> str:
    """Format institutional supervisory system prompt with live runtime variables."""
    symbol = context.get("symbol", "GOLD#")
    spec = INSTRUMENT_UNIVERSE.get(symbol) or INSTRUMENT_UNIVERSE.get(f"{symbol}#")
    digits = context.get("digits", spec.digits if spec else 2)
    pip_size = context.get("pip_size", spec.tick_size if spec else 0.01)

    utc_ts = context.get("utc_timestamp")
    if not utc_ts:
        utc_ts = now_utc().strftime("%Y-%m-%d %H:%M:%S UTC")

    from backend.app.core.friction_caps import get_max_spread_pct_of_sl

    _style = str(context.get("trade_style", "SCALP")).upper()
    from backend.app.core.risk_engine import (
        MIN_BLENDED_RR_SCALP,
        MIN_BLENDED_RR_SWING,
        MIN_TP1_RR_SCALP,
        MIN_TP1_RR_SWING,
        MIN_TP2_RR_SCALP,
        MIN_TP2_RR_SWING,
    )
    _caps_scalp = get_max_spread_pct_of_sl(symbol, "SCALP")
    _caps_swing = get_max_spread_pct_of_sl(symbol, "SWING")
    _caps_now = _caps_scalp if _style == "SCALP" else _caps_swing

    prompt = INSTITUTIONAL_5_GATE_SUPERVISOR_PROMPT.format(
        min_tp1_rr_scalp=MIN_TP1_RR_SCALP,
        min_tp1_rr_swing=MIN_TP1_RR_SWING,
        min_tp2_rr_scalp=MIN_TP2_RR_SCALP,
        min_tp2_rr_swing=MIN_TP2_RR_SWING,
        min_blended_rr_scalp=MIN_BLENDED_RR_SCALP,
        min_blended_rr_swing=MIN_BLENDED_RR_SWING,
        symbol=symbol,
        asset_class=context.get("asset_class", spec.asset_class if spec else "COMMODITIES"),
        digits=digits,
        pip_size=pip_size,
        htf_bias_consensus=context.get("htf_bias_consensus", "NEUTRAL (H4/H2/H1)"),
        m15_candidates_summary=context.get("m15_candidates_summary", "M15 structural levels computed dynamically."),
        structure_tf=context.get("structure_tf", "M15"),
        swing_sl_floor_atr=context.get("swing_sl_floor_atr", 1.5),
        min_h1_efficiency=context.get("min_h1_efficiency", 0.25),
        h1_efficiency=context.get("h1_efficiency", "N/A"),
        h1_bos_direction=context.get("h1_bos_direction", "NONE"),
        trade_style=context.get("trade_style", "SCALP"),
        planning_tf=context.get("planning_tf", "H4/H2/H1"),
        execution_tf=context.get("execution_tf", "M1"),
        utc_timestamp=utc_ts,
        active_session=context.get("active_session", "LONDON_OPEN"),
        rollover_blackout_status=context.get("rollover_blackout_status", "INACTIVE (Normal Trading Hours)"),
        bid=context.get("bid", 0.0),
        ask=context.get("ask", 0.0),
        current_spread_points=context.get("current_spread_points", 0),
        spread_pct_of_sl=context.get("spread_pct_of_sl", 0.0),
        max_spread_pct_of_sl=_caps_now,
        scalp_spread_cap_pct=_caps_scalp,
        swing_spread_cap_pct=_caps_swing,
        htf_atr=context.get("htf_atr", 1.25 if digits == 2 else 0.0015),
        ltf_atr=context.get("ltf_atr", 0.45 if digits == 2 else 0.0005),
        adr_used_pct=context.get("adr_used_pct", 45.0),
        dealing_range_pct=context.get("dealing_range_pct", 50.0),
        key_liquidity_levels=context.get("key_liquidity_levels", "PDH: N/A | PDL: N/A | HTF EMA21: N/A | HTF EMA50: N/A"),
        last_3_candles_anatomy=context.get("last_3_candles_anatomy", "Standard candle range & volume (ATR mult ~1.0)"),
        upcoming_high_impact_news=context.get("upcoming_high_impact_news", "None (No Tier-1 news in next 60m)"),
        open_positions_summary=context.get("open_positions_summary", "None (Zero Exposure)"),
        active_learned_rules_json=context.get("active_learned_rules_json", "[]"),
        candidate_sl=context.get("candidate_sl", "N/A"),
        candidate_tp1_nearest_h1=context.get("candidate_tp1_nearest_h1", "N/A"),
        candidate_tp2_nearest_h4=context.get("candidate_tp2_nearest_h4", "N/A"),
    )
    lessons_block = str(context.get("validated_lessons_block") or "").strip()
    if lessons_block:
        prompt = f"{prompt}\n\n{lessons_block}"
    return prompt

def sanitize_gemini_api_key(raw_key: Optional[str]) -> str:
    """Strip surrounding whitespace, quotes, zero-width chars, and accidental env prefixes."""
    if not raw_key:
        return ""
    cleaned = str(raw_key).replace("\u200b", "").replace("\ufeff", "").strip()
    for prefix in ("GEMINI_API_KEY=", "GOOGLE_API_KEY="):
        if cleaned.upper().startswith(prefix):
            cleaned = cleaned[len(prefix):].strip()
    cleaned = cleaned.strip('"').strip("'").strip()
    return cleaned


def build_gemini_client(api_key: str, *, prefer_vertex: bool = False) -> Tuple[genai.Client, str]:
    """Build the official google-genai Client.

    - Defaults to Google AI Studio (`generativelanguage.googleapis.com`, `v1beta`), which accepts
      both classic `AIza...` keys and Gemini Developer API `AQ.` keys (including `gemini-3.8-flash`
      and `gemini-3.5-flash-lite`).
    - When `prefer_vertex=True` (fallback for Vertex AI Express-only `AQ.` keys when AI Studio
      returns `API_KEY_INVALID`), routes to `vertexai=True` (`aiplatform.googleapis.com`).
    """
    cleaned = sanitize_gemini_api_key(api_key)
    if prefer_vertex and cleaned.startswith("AQ."):
        return genai.Client(vertexai=True, api_key=cleaned), "VERTEX_AI_EXPRESS"
    return genai.Client(api_key=cleaned, http_options={"api_version": "v1beta"}), "AI_STUDIO"


class ScreenVerdictSchema(BaseModel):
    """Compact Stage-0 screen output returned by the fast SCREEN model."""

    bias: str = Field(..., description="BULLISH, BEARISH, or NEUTRAL")
    setup_present: bool = Field(..., description="True only if an actionable near-term setup exists")
    zone: str = Field(default="", description="Short price zone or structure level (e.g. '2640-2645 M15 demand')")


class GeminiSupervisor:
    """Supervises live pair setups and writes analysis reports."""

    def __init__(self):
        self._cached_api_key: Optional[str] = None
        self._client: Optional[genai.Client] = None
        self._model_name: str = "gemini-3.8-flash"
        self._cached_screen_api_key: Optional[str] = None
        self._screen_client: Optional[genai.Client] = None
        self._screen_model_name: str = "gemini-3.5-flash"

    def reload_client(self) -> None:
        """Reset cached clients to force re-initialization on next call."""
        self._cached_api_key = None
        self._client = None
        self._cached_screen_api_key = None
        self._screen_client = None
        logger.info("Reset Gemini supervisor client cache (screen + decision).")

    def _resolve_role_key_and_model(self, st: Optional[AppSettings], role: str) -> Tuple[str, str]:
        """Resolve (raw_api_key, model_name) for 'screen' or 'decision' from AppSettings (no hardcoded call-site models)."""
        if not st:
            return "", ("gemini-3.5-flash" if role == "screen" else "gemini-3.8-flash")

        use_same = bool(getattr(st, "gemini_use_same_key", True))
        if role == "screen":
            raw_model = (
                getattr(st, "gemini_screen_model", None) or "gemini-3.5-flash"
            ).strip().removeprefix("models/")
            enc = (
                getattr(st, "gemini_decision_api_key_enc", None)
                or st.gemini_api_key_enc
                or getattr(st, "gemini_screen_api_key_enc", None)
            ) if use_same else (
                getattr(st, "gemini_screen_api_key_enc", None)
                or st.gemini_api_key_enc
            )
        else:
            raw_model = (
                getattr(st, "gemini_decision_model", None)
                or st.gemini_live_model
                or "gemini-3.8-flash"
            ).strip().removeprefix("models/")
            enc = (
                getattr(st, "gemini_decision_api_key_enc", None)
                or st.gemini_api_key_enc
            )

        raw_key = sanitize_gemini_api_key(crypto_vault.decrypt_secret(enc)) if enc else ""
        return raw_key, raw_model

    def get_screen_client(self, db: Optional[Session] = None) -> Tuple[Optional[genai.Client], str]:
        """Dynamically initialize or refresh the SCREEN tier google-genai Client from AppSettings."""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            st = db.query(AppSettings).filter_by(id=1).first()
            raw_key, raw_model = self._resolve_role_key_and_model(st, "screen")
            self._screen_model_name = raw_model or self._screen_model_name
            if not raw_key:
                return None, self._screen_model_name
            if raw_key != self._cached_screen_api_key or self._screen_client is None:
                self._screen_client, key_mode = build_gemini_client(raw_key)
                self._cached_screen_api_key = raw_key
                logger.info(
                    f"Initialized SCREEN google-genai Client ({key_mode}) with model: {self._screen_model_name}"
                )
            return self._screen_client, self._screen_model_name
        except Exception as e:
            logger.warning(f"Failed to initialize SCREEN google-genai Client: {e}")
            return None, self._screen_model_name
        finally:
            if close_db:
                db.close()

    def get_decision_client(self, db: Optional[Session] = None) -> Tuple[Optional[genai.Client], str]:
        """Dynamically initialize or refresh the DECISION tier google-genai Client from AppSettings."""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            st = db.query(AppSettings).filter_by(id=1).first()
            raw_key, raw_model = self._resolve_role_key_and_model(st, "decision")
            # Auto-migrate deprecated 2.5 or 2.0 models in live setting
            if raw_model and ("2.5" in raw_model or "2.0" in raw_model):
                raw_model = "gemini-3.8-flash"
            self._model_name = raw_model or self._model_name
            if not raw_key:
                return None, self._model_name

            if raw_key != self._cached_api_key or self._client is None:
                self._client, key_mode = build_gemini_client(raw_key)
                self._cached_api_key = raw_key
                logger.info(
                    f"Initialized DECISION google-genai Client ({key_mode}) with model: {self._model_name}"
                )

            return self._client, self._model_name
        except Exception as e:
            logger.warning(f"Failed to initialize DECISION google-genai Client: {e}")
            return None, self._model_name
        finally:
            if close_db:
                db.close()

    def get_client(self, db: Optional[Session] = None) -> Tuple[Optional[genai.Client], str]:
        """Backward-compatible alias returning the DECISION tier client and model."""
        return self.get_decision_client(db=db)

    def _safe_wait_output(self, packet: MarketPacket, reason: str) -> GeminiSupervisoryOutput:
        """Strict WAIT output used on any Gemini API error or timeout (never trade)."""
        return GeminiSupervisoryOutput(
            decision="WAIT",
            direction="NONE",
            trade_style="NONE",
            confidence_score=0,
            market_regime="HIGH_VOLATILITY_CHOP",
            risk_assessment="SAFE_WAIT_ON_LLM_FAILURE",
            entry_price=None,
            stop_loss=None,
            take_profit_1=None,
            take_profit_2=None,
            trade_plan_thesis=f"WAIT: {reason}",
            reasons=[reason],
            invalidation_condition="Wait for next healthy model evaluation.",
        )

    async def screen_pair(
        self,
        packet: MarketPacket,
        account_type: str = "DEMO",
        db: Optional[Session] = None,
        call_purpose: str = "SCREEN_SCAN",
    ) -> Dict[str, Any]:
        """
        Tier-1 SCREEN model: compact prompt returning ONLY {bias, setup_present, zone}.
        Any failure or timeout returns setup_present=False (safe WAIT, never trade).
        """
        import asyncio
        from backend.app.core.config import settings as app_cfg

        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            client, screen_model = self.get_screen_client(db=db)
            if client is None:
                return {
                    "bias": "NEUTRAL",
                    "setup_present": False,
                    "zone": "",
                    "model_used": screen_model,
                    "tokens_used": 0,
                    "latency_ms": 0,
                    "error": "NO_SCREEN_API_KEY",
                }

            htf_cons = (packet.htf_bias_consensus or {}).get("consensus", "NEUTRAL")
            m15 = (packet.timeframe_breakdown or {}).get("M15", {})
            h1 = (packet.timeframe_breakdown or {}).get("H1", {})
            compact = {
                "sym": packet.symbol,
                "sess": packet.session_tag,
                "bid": packet.bid,
                "spread": packet.spread_points,
                "atr": round(float(getattr(packet, "atr14", 0.0) or 0.0), 5),
                "htf": htf_cons,
                "h1_trend": h1.get("trend"),
                "m15_trend": m15.get("trend"),
                "m15_rsi": m15.get("rsi14"),
                "m15_highs": (m15.get("key_highs") or [])[:2],
                "m15_lows": (m15.get("key_lows") or [])[:2],
                "pdh": packet.pdh,
                "pdl": packet.pdl,
                "cands": list((packet.candidate_signals or {}).keys()),
                "news": bool((packet.news_blackout or {}).get("is_blackout")),
            }
            prompt = (
                "Fast FX/CFD setup screener. Given compact market snapshot JSON, reply ONLY with "
                "{bias: BULLISH|BEARISH|NEUTRAL, setup_present: true|false, zone: short price zone}. "
                "Set setup_present=true ONLY if price is near a clean actionable structure/pullback/breakout "
                "aligned with HTF or clear range extreme.\n"
                f"{json.dumps(compact, separators=(',', ':'))}"
            )
            timeout_sec = max(5.0, float(getattr(app_cfg, "LLM_REQUEST_TIMEOUT_SEC", 20.0) or 20.0))
            t0 = time.perf_counter()
            resp = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=screen_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=ScreenVerdictSchema,
                        temperature=0.1,
                        max_output_tokens=512,
                        thinking_config=types.ThinkingConfig(thinking_budget=0),
                    ),
                ),
                timeout=timeout_sec,
            )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            ledger = record_gemini_usage(
                db=db,
                model_id=screen_model,
                call_purpose=call_purpose,
                response=resp,
                latency_ms=latency_ms,
                symbol=packet.symbol,
                account_type=account_type,
            )
            tokens_used = int(ledger.total_tokens) if ledger else 0
            if not resp or not resp.text:
                return {
                    "bias": "NEUTRAL",
                    "setup_present": False,
                    "zone": "",
                    "model_used": screen_model,
                    "tokens_used": tokens_used,
                    "latency_ms": latency_ms,
                    "error": "EMPTY_SCREEN_RESPONSE",
                }
            def _parse_screen_payload(text: str) -> Dict[str, Any]:
                raw_text = (text or "").strip()
                try:
                    payload = json.loads(raw_text)
                except json.JSONDecodeError:
                    start = raw_text.find("{")
                    end = raw_text.rfind("}")
                    if start < 0 or end <= start:
                        raise
                    payload = json.loads(raw_text[start : end + 1])
                if not isinstance(payload, dict):
                    raise ValueError("SCREEN_JSON_NOT_OBJECT")
                return payload

            try:
                payload = _parse_screen_payload(resp.text or "")
            except Exception:
                # Some Flash responses ignore the schema and wrap prose; retry once without schema.
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=screen_model,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.1,
                            max_output_tokens=512,
                            thinking_config=types.ThinkingConfig(thinking_budget=0),
                        ),
                    ),
                    timeout=timeout_sec,
                )
                ledger = record_gemini_usage(
                    db=db,
                    model_id=screen_model,
                    call_purpose=call_purpose,
                    response=resp,
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    symbol=packet.symbol,
                    account_type=account_type,
                )
                tokens_used = int(ledger.total_tokens) if ledger else tokens_used
                payload = _parse_screen_payload(resp.text or "")
            parsed = ScreenVerdictSchema(**payload)
            bias_clean = (parsed.bias or "NEUTRAL").strip().upper()
            if bias_clean not in ("BULLISH", "BEARISH", "NEUTRAL"):
                bias_clean = "NEUTRAL"
            logger.info(
                f"[SCREEN] {packet.symbol} model={screen_model} tokens={tokens_used} "
                f"latency={latency_ms}ms bias={bias_clean} setup_present={parsed.setup_present} zone={parsed.zone}"
            )
            return {
                "bias": bias_clean,
                "setup_present": bool(parsed.setup_present),
                "zone": (parsed.zone or "")[:120],
                "model_used": screen_model,
                "tokens_used": tokens_used,
                "latency_ms": latency_ms,
                "error": None,
            }
        except Exception as exc:
            logger.warning(f"[SCREEN] {packet.symbol} failed/timed out ({exc}) -> WAIT (setup_present=False)")
            return {
                "bias": "NEUTRAL",
                "setup_present": False,
                "zone": "",
                "model_used": self._screen_model_name,
                "tokens_used": 0,
                "latency_ms": 0,
                "error": str(exc)[:200],
            }
        finally:
            if close_db:
                db.close()

    def get_active_rules(self, symbol: str, db: Optional[Session] = None) -> List[Dict[str, Any]]:
        """Fetch active LIVE and LOCKED rules for symbol."""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            from backend.app.ai_brain.rule_engine import is_enforceable

            clean = symbol.rstrip("#")
            rules = (
                db.query(LearnedPairRule)
                .filter(
                    (LearnedPairRule.symbol == symbol)
                    | (LearnedPairRule.symbol == clean)
                    | (LearnedPairRule.symbol == f"{clean}#"),
                    LearnedPairRule.status.in_(["LIVE", "LOCKED"]),
                )
                .all()
            )
            return [
                {
                    "rule_code": r.rule_code,
                    "mode": r.mode,
                    "status": r.status,
                    "condition": r.condition_json,
                    "action": r.action_json,
                }
                for r in rules
                if is_enforceable(r.condition_json)
            ]
        finally:
            if close_db:
                db.close()

    def get_pair_pattern_memory(self, symbol: str, db: Optional[Session] = None) -> List[Dict[str, Any]]:
        """Fetch symbol-specific pattern memory scorecard rows (isolated GOLD# vs BTCUSD#)."""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            from backend.app.db.models import PairPatternMemory
            clean = symbol.rstrip("#")
            records = (
                db.query(PairPatternMemory)
                .filter(
                    (PairPatternMemory.symbol == symbol)
                    | (PairPatternMemory.symbol == clean)
                    | (PairPatternMemory.symbol == f"{clean}#")
                )
                .order_by(PairPatternMemory.win_rate_pct.desc())
                .all()
            )
            return [
                {
                    "pattern_signature": r.pattern_signature,
                    "mode": r.mode,
                    "status": r.status,
                    "win_rate_pct": float(r.win_rate_pct),
                    "wins": r.wins,
                    "losses": r.losses,
                    "avg_r_multiple": float(r.avg_r_multiple),
                    "net_pnl_usd": float(r.net_pnl_usd),
                    "last_ai_lesson": r.last_ai_lesson,
                }
                for r in records
            ]
        finally:
            if close_db:
                db.close()

    def _fallback_deterministic_supervision(
        self,
        packet: MarketPacket,
        active_rules: List[Dict[str, Any]],
        pattern_memory: Optional[List[Dict[str, Any]]] = None,
    ) -> GeminiSupervisoryOutput:
        """
        High-fidelity deterministic supervisory logic used when Gemini API key is offline or in mock test mode.
        """
        digits = 2 if ("GOLD" in packet.symbol or "BTC" in packet.symbol or "ETH" in packet.symbol or "SOL" in packet.symbol) else (3 if "JPY" in packet.symbol else 5)
        spread_price = (packet.ask - packet.bid) if (packet.ask > packet.bid and packet.bid > 0) else (packet.spread_points * (10 ** -digits) if packet.spread_points > 0 else 0.0001)

        # 1. Check Macro News Blackout
        if packet.news_blackout.get("is_blackout"):
            ev_title = packet.news_blackout.get("event_title", "Tier-1 Event")
            reason = packet.news_blackout.get("blackout_reason", "News blackout active.")
            return GeminiSupervisoryOutput(
                market_regime="NEWS_BLACKOUT",
                decision="WAIT",
                recommended_mode="NONE",
                confidence=0.95,
                news_and_macro_summary=f"Active high-impact release: {ev_title}.",
                trade_plan_thesis=f"Trading suspended due to {reason}",
                bullish_factors=[],
                bearish_factors=[reason],
            )

        # 2. Check if live quotes are available
        if packet.bid <= 0.0:
            return GeminiSupervisoryOutput(
                market_regime="HIGH_VOLATILITY_CHOP",
                decision="WAIT",
                recommended_mode="NONE",
                confidence=0.50,
                bullish_factors=[],
                bearish_factors=["Quotes unavailable"],
                news_and_macro_summary="Market quotes currently disconnected.",
                trade_plan_thesis=f"Waiting for live MT5 quote feeds for {packet.symbol}.",
            )

        # 2. Check Candidate Signals from Strategy Sandbox
        scalp_sig = packet.candidate_signals.get("scalp_signal")
        swing_sig = packet.candidate_signals.get("swing_signal")

        # Evaluate Scalp Signal
        if scalp_sig and scalp_sig.get("signal"):
            direction = scalp_sig["signal"]
            entry = float(scalp_sig["entry"])
            sl = float(scalp_sig["sl"])
            tp1 = float(scalp_sig["tp1"])
            tp2 = float(scalp_sig["tp2"])

            regime = "TRENDING_UP" if direction == "BUY" else "TRENDING_DOWN"
            if packet.scalp_bias_m15_h1 == "CHOP":
                regime = "RANGE_SWEEP"

            # Check rule blocking with condition evaluation
            blocked = False
            block_reason = ""
            for r in active_rules:
                if r.get("mode") in ("SCALP", "BOTH"):
                    cond = r.get("condition") or {}
                    if isinstance(cond, str):
                        try:
                            cond = json.loads(cond)
                        except Exception:
                            cond = {}
                    filt_act = cond.get("filter_action", "")
                    indicator = cond.get("indicator", "")
                    # Match direction
                    if filt_act in (f"BLOCK_{direction}", "BLOCK_ALL"):
                        if indicator == "news_guard" and packet.news_blackout.get("is_blackout", False):
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}: Tier-1 news blackout"
                            break
                        elif indicator == "market_regime" and packet.scalp_bias_m15_h1 == "CHOP":
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}: Low-volatility chop"
                            break
                        elif indicator == "ema_trend" and ((direction == "BUY" and packet.swing_bias_h4_d1 == "BEARISH") or (direction == "SELL" and packet.swing_bias_h4_d1 == "BULLISH")):
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}: Higher-timeframe counter-trend"
                            break
                        elif filt_act == "BLOCK_ALL":
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}"
                            break

            if blocked:
                return GeminiSupervisoryOutput(
                    market_regime=regime,
                    decision="WAIT",
                    recommended_mode="NONE",
                    confidence=0.70,
                    entry_price=entry,
                    stop_loss=sl,
                    tp1=tp1,
                    tp2=tp2,
                    bullish_factors=["Strategy scalp trigger"] if direction == "BUY" else [],
                    bearish_factors=["Strategy scalp trigger"] if direction == "SELL" else [],
                    news_and_macro_summary="No macro blackout. Setup blocked by learned rule.",
                    trade_plan_thesis=f"Candidate scalp setup rejected: {block_reason}",
                )

            # Valid Scalp Setup
            bull_factors = [f"Scalp {scalp_sig['strategy_name']} trigger"] if direction == "BUY" else []
            bear_factors = [f"Scalp {scalp_sig['strategy_name']} trigger"] if direction == "SELL" else []
            if packet.scalp_bias_m15_h1 == "BULLISH":
                bull_factors.append("M15/H1 EMA trend alignment")
            elif packet.scalp_bias_m15_h1 == "BEARISH":
                bear_factors.append("M15/H1 EMA trend alignment")

            scalp_upcoming = UpcomingSetupPlan(
                watch_bias="BULLISH_WATCH" if direction == "BUY" else "BEARISH_WATCH",
                setup_mode="SCALP",
                trade_style="SCALP",
                asset_class=packet.asset_class,
                planning_tf="M15",
                execution_tf="M5",
                trigger_zone_low=round(entry - (spread_price * 2), digits),
                trigger_zone_high=round(entry + (spread_price * 2), digits),
                trigger_price=entry,
                planned_entry=entry,
                planned_sl=sl,
                planned_tp1=tp1,
                planned_tp2=tp2,
                rr_ratio=round(abs(tp2 - entry) / max(0.0001, abs(entry - sl)), 2),
                projected_rr=round(abs(tp2 - entry) / max(0.0001, abs(entry - sl)), 2),
                readiness_pct=95,
                trigger_condition=f"M15 Scalp {direction} trigger confirmed on {packet.symbol}",
                invalidation_level=sl,
                invalidation_price=sl,
                expected_window="Immediate / Next 15 mins",
                expires_at=(now_utc() + timedelta(hours=2)).isoformat(),
                distance_pips_or_pct=round(abs(packet.bid - entry) if packet.bid > 0 else 0.0, digits),
                proximity_pct=95.0,
                spread_impact_pct=round((spread_price / max(0.0001, abs(entry - sl))) * 100, 1),
            )

            return GeminiSupervisoryOutput(
                market_regime=regime,
                decision="EXECUTE_SCALP",
                recommended_mode="SCALP",
                confidence=0.85,
                entry_price=entry,
                stop_loss=sl,
                tp1=tp1,
                tp2=tp2,
                bullish_factors=bull_factors,
                bearish_factors=bear_factors,
                news_and_macro_summary="Normal volatility window. No macro blackout.",
                trade_plan_thesis=(
                    f"Approved algorithmic Scalp {direction} on {packet.symbol}. "
                    f"Entry {entry}, Hard SL {sl}, TP1 {tp1} (+1.5R partial), TP2 {tp2}. "
                    f"Reason: {scalp_sig.get('reason', 'Confluence confirmed')}"
                ),
                upcoming_setup=scalp_upcoming,
            )

        # Evaluate Swing Signal
        if swing_sig and swing_sig.get("signal"):
            direction = swing_sig["signal"]
            entry = float(swing_sig["entry"])
            sl = float(swing_sig["sl"])
            tp1 = float(swing_sig["tp1"])
            tp2 = float(swing_sig["tp2"])

            regime = "TRENDING_UP" if direction == "BUY" else "TRENDING_DOWN"

            # Check rule blocking with condition evaluation for SWING
            blocked = False
            block_reason = ""
            for r in active_rules:
                if r.get("mode") in ("SWING", "BOTH"):
                    cond = r.get("condition") or {}
                    if isinstance(cond, str):
                        try:
                            cond = json.loads(cond)
                        except Exception:
                            cond = {}
                    filt_act = cond.get("filter_action", "")
                    indicator = cond.get("indicator", "")
                    if filt_act in (f"BLOCK_{direction}", "BLOCK_ALL"):
                        if indicator == "news_guard" and packet.news_blackout.get("is_blackout", False):
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}: Tier-1 news blackout"
                            break
                        elif indicator == "market_regime" and packet.scalp_bias_m15_h1 == "CHOP":
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}: Low-volatility chop"
                            break
                        elif indicator == "ema_trend" and ((direction == "BUY" and packet.swing_bias_h4_d1 == "BEARISH") or (direction == "SELL" and packet.swing_bias_h4_d1 == "BULLISH")):
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}: Higher-timeframe counter-trend"
                            break
                        elif filt_act == "BLOCK_ALL":
                            blocked = True
                            block_reason = f"Blocked by rule {r['rule_code']}"
                            break

            if blocked:
                return GeminiSupervisoryOutput(
                    market_regime=regime,
                    decision="WAIT",
                    recommended_mode="NONE",
                    confidence=0.70,
                    entry_price=entry,
                    stop_loss=sl,
                    tp1=tp1,
                    tp2=tp2,
                    bullish_factors=["Strategy swing trigger"] if direction == "BUY" else [],
                    bearish_factors=["Strategy swing trigger"] if direction == "SELL" else [],
                    news_and_macro_summary="No macro blackout. Setup blocked by learned rule.",
                    trade_plan_thesis=f"Candidate swing setup rejected: {block_reason}",
                )
            swing_upcoming = UpcomingSetupPlan(
                watch_bias="BULLISH_WATCH" if direction == "BUY" else "BEARISH_WATCH",
                setup_mode="SWING",
                trade_style="SWING",
                asset_class=packet.asset_class,
                planning_tf="H4",
                execution_tf="H1",
                trigger_zone_low=round(entry - (spread_price * 3), digits),
                trigger_zone_high=round(entry + (spread_price * 3), digits),
                trigger_price=entry,
                planned_entry=entry,
                planned_sl=sl,
                planned_tp1=tp1,
                planned_tp2=tp2,
                rr_ratio=round(abs(tp2 - entry) / max(0.0001, abs(entry - sl)), 2),
                projected_rr=round(abs(tp2 - entry) / max(0.0001, abs(entry - sl)), 2),
                readiness_pct=90,
                trigger_condition=f"H1/H4 Swing {direction} structure confirmed on {packet.symbol}",
                invalidation_level=sl,
                invalidation_price=sl,
                expected_window="Next 1-4 hours",
                expires_at=(now_utc() + timedelta(hours=24)).isoformat(),
                distance_pips_or_pct=round(abs(packet.bid - entry) if packet.bid > 0 else 0.0, digits),
                proximity_pct=90.0,
                spread_impact_pct=round((spread_price / max(0.0001, abs(entry - sl))) * 100, 1),
            )

            return GeminiSupervisoryOutput(
                market_regime=regime,
                decision="EXECUTE_SWING",
                recommended_mode="SWING",
                confidence=0.82,
                entry_price=entry,
                stop_loss=sl,
                tp1=tp1,
                tp2=tp2,
                bullish_factors=[f"Swing {swing_sig['strategy_name']}"] if direction == "BUY" else [],
                bearish_factors=[f"Swing {swing_sig['strategy_name']}"] if direction == "SELL" else [],
                news_and_macro_summary="Clear macro horizon. Higher timeframe swing structure confirmed.",
                trade_plan_thesis=(
                    f"Approved algorithmic Swing {direction} on {packet.symbol}. "
                    f"Entry {entry}, SL {sl}, TP1 {tp1}, TP2 {tp2}."
                ),
                upcoming_setup=swing_upcoming,
            )

        # Default Neutral Scan - Synthesize high-probability upcoming trade setup
        regime = "HIGH_VOLATILITY_CHOP" if packet.scalp_bias_m15_h1 == "CHOP" else "RANGE_SWEEP"
        price = packet.ask if packet.ask > 0 else (packet.bid or 1.0)
        is_bullish = packet.scalp_bias_m15_h1 == "BULLISH" or packet.swing_bias_h4_d1 == "BULLISH"
        bias = "BULLISH_WATCH" if is_bullish else "BEARISH_WATCH"
        from backend.app.core.instruments import get_atr_fallback
        atr_est = max(get_atr_fallback(packet.symbol), spread_price * 8)

        if is_bullish:
            p_entry = round(price - (atr_est * 0.4), digits)
            p_sl = round(p_entry - atr_est, digits)
            p_tp1 = round(p_entry + (1.5 * atr_est), digits)
            p_tp2 = round(p_entry + (3.0 * atr_est), digits)
            t_low = round(p_entry - (atr_est * 0.2), digits)
            t_high = round(p_entry + (atr_est * 0.2), digits)
            cond = f"Wait for M15 liquidity sweep below session low into FVG support ({t_low}-{t_high})"
        else:
            p_entry = round(price + (atr_est * 0.4), digits)
            p_sl = round(p_entry + atr_est, digits)
            p_tp1 = round(p_entry - (1.5 * atr_est), digits)
            p_tp2 = round(p_entry - (3.0 * atr_est), digits)
            t_low = round(p_entry - (atr_est * 0.2), digits)
            t_high = round(p_entry + (atr_est * 0.2), digits)
            cond = f"Wait for M15 liquidity sweep above session high into FVG supply ({t_low}-{t_high})"

        neutral_upcoming = UpcomingSetupPlan(
            watch_bias=bias,
            setup_mode="SCALP",
            trade_style="SCALP",
            asset_class=packet.asset_class,
            planning_tf="M15",
            execution_tf="M5",
            trigger_zone_low=t_low,
            trigger_zone_high=t_high,
            trigger_price=p_entry,
            planned_entry=p_entry,
            planned_sl=p_sl,
            planned_tp1=p_tp1,
            planned_tp2=p_tp2,
            rr_ratio=3.0,
            projected_rr=3.0,
            readiness_pct=65,
            trigger_condition=cond,
            invalidation_level=p_sl,
            invalidation_price=p_sl,
            expected_window="Next 1-3 hours / Session overlap",
            expires_at=(now_utc() + timedelta(hours=2)).isoformat(),
            distance_pips_or_pct=round(abs(price - p_entry), digits),
            proximity_pct=65.0,
            spread_impact_pct=round((spread_price / max(0.0001, abs(p_entry - p_sl))) * 100, 1),
        )

        return GeminiSupervisoryOutput(
            market_regime=regime,
            decision="WAIT",
            recommended_mode="NONE",
            confidence=0.60,
            bullish_factors=["H4/D1 Trend: " + packet.swing_bias_h4_d1],
            bearish_factors=["No active strategy entry signal triggered"],
            news_and_macro_summary=f"USD Bias: {packet.cross_pair_momentum.get('usd_bias')}",
            trade_plan_thesis=f"Scanning {packet.symbol}. Current price {packet.bid}/{packet.ask}. Waiting for trigger zone confluence.",
            upcoming_setup=neutral_upcoming,
        )

    async def analyze_pair(
        self,
        packet: MarketPacket,
        account_type: str = "DEMO",
        db: Optional[Session] = None,
        call_purpose: str = "LIVE_SCAN",
    ) -> GeminiAnalysisReport:
        """
        Execute supervisory analysis for a pair, save GeminiAnalysisReport to MySQL,
        and broadcast to WebSocket subscribers.
        """
        close_initial_db = False
        if db is None:
            initial_db = SessionLocal()
            close_initial_db = True
        else:
            initial_db = db

        try:
            client, model_name = self.get_client(db=initial_db)
            active_rules = self.get_active_rules(packet.symbol, db=initial_db)
            pattern_memory = self.get_pair_pattern_memory(packet.symbol, db=initial_db)
            st = initial_db.query(AppSettings).filter_by(id=1).first()
            pair_bot = initial_db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == packet.symbol) | (TradingPairBot.symbol == f"{packet.symbol}#")
            ).first()
            scalp_p_tf = getattr(st, "scalp_planning_tf", "M15") if st else "M15"
            scalp_e_tf = getattr(st, "scalp_execution_tf", "M5") if st else "M5"
            swing_p_tf = getattr(st, "swing_planning_tf", "H4") if st else "H4"
            swing_e_tf = getattr(st, "swing_execution_tf", "H1") if st else "H1"
            scan_mins = max(1, (st.global_scan_interval_sec if st else 300) // 60) if st else 5
            max_sp = pair_bot.max_spread_points if pair_bot else 80
        finally:
            if close_initial_db:
                initial_db.close()

        try:
            analysis_result: Optional[GeminiSupervisoryOutput] = None
            response = None
            latency_ms = 0
            chosen_model = model_name.replace("models/", "") if model_name else "gemini-3.8-flash"
            prompt_context: Dict[str, Any] = {
                "planning_tf": scalp_p_tf,
                "execution_tf": scalp_e_tf,
            }

            if client is not None:
                try:
                    prompt_payload = {
                        "symbol": packet.symbol,
                        "asset_class": packet.asset_class,
                        "timestamp_ist": packet.timestamp_ist,
                        "bid": packet.bid,
                        "ask": packet.ask,
                        "spread_points": packet.spread_points,
                        "pdh": packet.pdh,
                        "pdl": packet.pdl,
                        "swing_bias_h4_d1": packet.swing_bias_h4_d1,
                        "scalp_bias_m15_h1": packet.scalp_bias_m15_h1,
                        "timeframes": packet.timeframe_breakdown,
                        "detected_patterns": packet.detected_patterns,
                        "candidate_signals": packet.candidate_signals,
                        "cross_pair_momentum": packet.cross_pair_momentum,
                        "news_blackout": packet.news_blackout,
                        "active_learned_rules": active_rules,
                        "symbol_pattern_memory": pattern_memory,
                    }

                    user_content = (
                        f"Analyze the following XM Global market packet and candidate strategy signals:\n\n"
                        f"{json.dumps(prompt_payload, indent=2)}\n\n"
                        f"Provide your structured supervisory judgment conforming strictly to the response schema."
                    )

                    # Decision calls use only the configured decision model (no hardcoded fallback names).
                    clean_m = model_name.strip().removeprefix("models/")
                    ordered_models = [clean_m] if clean_m else []

                    response = None
                    last_err = None
                    chosen_model = clean_m
                    latency_ms = 0

                    spec = get_symbol_spec(packet.symbol)
                    digits = spec.digits if spec else 2
                    pip_size = spec.tick_size if spec else 0.01

                    # ATR from packet or defaults
                    packet_atr = getattr(packet, "atr14", 0.0)
                    htf_atr = round(packet_atr * 1.5, digits) if packet_atr > 0 else (1.25 if digits == 2 else 0.0015)
                    ltf_atr = round(packet_atr, digits) if packet_atr > 0 else (0.45 if digits == 2 else 0.0005)

                    scan_mode = (getattr(packet, "scan_mode", "") or "").upper()
                    if scan_mode not in ("SCALP", "SWING"):
                        scan_mode = "SCALP" if packet.candidate_signals.get("scalp_signal") else "SWING"
                    is_scalp = scan_mode == "SCALP"
                    from backend.app.ai_brain.swing_structure_engine import MIN_H1_EFFICIENCY_RATIO, consensus_for_mode
                    from backend.app.core.friction_caps import SWING_H1_ATR_SL_FLOOR_MULT
                    trade_tf = "H1" if not is_scalp else "M15"
                    htf_state = getattr(packet, "htf_bias_consensus", None) or {}
                    h1_struct = htf_state.get("h1_structure") or {}
                    plan_tf = scalp_p_tf if is_scalp else swing_p_tf
                    exec_tf = scalp_e_tf if is_scalp else swing_e_tf

                    # Calculate quantitative features
                    d1_breakdown = packet.timeframe_breakdown.get("D1", {})
                    adr14 = float(d1_breakdown.get("atr14", 0.0))
                    adr_used_pct = float((getattr(packet, "short_horizon_targets", None) or {}).get("adr_used_pct") or 0.0)

                    plan_data = packet.timeframe_breakdown.get(plan_tf, {})
                    p_highs = plan_data.get("key_highs", [])
                    p_lows = plan_data.get("key_lows", [])
                    if p_highs and p_lows:
                        mx = max(p_highs)
                        mn = min(p_lows)
                        p_curr = float(packet.bid) if packet.bid > 0 else float(plan_data.get("close", 1.0))
                        dealing_range_pct = round(max(0.0, min(100.0, ((p_curr - mn) / (mx - mn)) * 100.0)), 1) if mx > mn else 50.0
                    else:
                        dealing_range_pct = 50.0

                    h1_d = packet.timeframe_breakdown.get("H1", {})
                    h4_d = packet.timeframe_breakdown.get("H4", {})
                    e21_val = h4_d.get("ema21") or h1_d.get("ema21", "N/A")
                    e50_val = h4_d.get("ema50") or h1_d.get("ema50", "N/A")
                    pdh_val = f"{packet.pdh:.{digits}f}" if packet.pdh is not None else "N/A"
                    pdl_val = f"{packet.pdl:.{digits}f}" if packet.pdl is not None else "N/A"
                    key_liquidity_levels = f"PDH: {pdh_val} | PDL: {pdl_val} | HTF EMA21: {e21_val} | HTF EMA50: {e50_val}"

                    exec_d = packet.timeframe_breakdown.get(exec_tf, {})
                    pats = exec_d.get("detected_patterns", [])
                    pat_str = ", ".join(
                        p.get("pattern") or p.get("pattern_name") or p.get("name", "")
                        for p in pats[:3]
                    ).strip(", ") if pats else "Clean market structure"
                    if not pat_str:
                        pat_str = "Clean market structure"
                    last_3_candles_anatomy = f"{exec_tf} PA: {pat_str} (ATR14: {ltf_atr}, RSI14: {exec_d.get('rsi14', 50.0)})"

                    now_u = now_utc()
                    is_roll = (now_u.hour == 21 and now_u.minute >= 50) or (now_u.hour == 22) or (now_u.hour == 23 and now_u.minute <= 10)
                    rollover_blackout_status = "ACTIVE_BLACKOUT (21:50-23:10 UTC - Broker Server Rollover / Spread Blowout)" if is_roll else "INACTIVE (Liquid Trading Session)"

                    open_positions_summary = "None (Zero Exposure - 0/5 positions)"
                    try:
                        with SessionLocal() as count_db:
                            open_trades = count_db.query(TradeLedger).filter(TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"])).all()
                            if open_trades:
                                t_desc = [f"{t.symbol} {t.direction} {t.lots}L" for t in open_trades[:5]]
                                open_positions_summary = f"{len(open_trades)} Open: [{', '.join(t_desc)}]"
                    except Exception as oe:
                        logger.debug(f"Could not load open positions for prompt summary: {oe}")

                    # Compute constrained structural candidate levels (prefer pre-computed compute_short_horizon_targets from MarketPacket)
                    sh_t = getattr(packet, "short_horizon_targets", None) or {}
                    if sh_t.get("candidate_sl") and sh_t.get("candidate_tp1_nearest_h1") and sh_t.get("candidate_tp2_nearest_h4"):
                        cand_sl = round(float(sh_t["candidate_sl"]), digits)
                        cand_tp1 = round(float(sh_t["candidate_tp1_nearest_h1"]), digits)
                        cand_tp2 = round(float(sh_t["candidate_tp2_nearest_h4"]), digits)
                        if sh_t.get("dealing_range_pct") is not None:
                            dealing_range_pct = float(sh_t["dealing_range_pct"])
                    else:
                        cand_dir = "BUY" if packet.swing_bias_h4_d1 == "BULLISH" or packet.scalp_bias_m15_h1 == "BULLISH" else "SELL"
                        ref_entry = float(packet.ask if cand_dir == "BUY" else packet.bid) or float(h1_d.get("close") or 1.0)
                        trig_atr = float(exec_d.get("atr14") or ltf_atr or (ref_entry * 0.002))
                        front_run = 0.15 * trig_atr
                        cand_sl_dist = max(1.25 * trig_atr, 0.0001)
                        cand_sl = round((ref_entry - cand_sl_dist) if cand_dir == "BUY" else (ref_entry + cand_sl_dist), digits)

                        h1_highs = [float(x) - front_run for x in h1_d.get("key_highs", []) if float(x) - front_run > ref_entry]
                        h1_lows = [float(x) + front_run for x in h1_d.get("key_lows", []) if float(x) + front_run < ref_entry]
                        h4_highs = [float(x) - front_run for x in h4_d.get("key_highs", []) if float(x) - front_run > ref_entry]
                        h4_lows = [float(x) + front_run for x in h4_d.get("key_lows", []) if float(x) + front_run < ref_entry]

                        if cand_dir == "BUY":
                            cand_tp1 = min(h1_highs) if h1_highs else (ref_entry + 1.40 * cand_sl_dist)
                            cand_tp2 = min(h4_highs) if h4_highs else (ref_entry + 2.20 * cand_sl_dist)
                        else:
                            cand_tp1 = max(h1_lows) if h1_lows else (ref_entry - 1.40 * cand_sl_dist)
                            cand_tp2 = max(h4_lows) if h4_lows else (ref_entry - 2.20 * cand_sl_dist)

                        adr_cap = (0.65 if is_scalp else 1.25) * adr14 if adr14 > 0 else 0.0
                        spec_cap = float(getattr(spec, "max_tp_price_distance", 0.0) or 0.0) if spec else 0.0
                        caps = [c for c in (adr_cap, spec_cap) if c > 0]
                        if caps:
                            hard_cap = min(caps)
                            if abs(cand_tp2 - ref_entry) > hard_cap:
                                cand_tp2 = (ref_entry + hard_cap) if cand_dir == "BUY" else (ref_entry - hard_cap)
                            if abs(cand_tp1 - ref_entry) > hard_cap:
                                cand_tp1 = (ref_entry + hard_cap * 0.70) if cand_dir == "BUY" else (ref_entry - hard_cap * 0.70)

                        cand_tp1 = round(cand_tp1, digits)
                        cand_tp2 = round(cand_tp2, digits)

                    spread_price_val = (
                        abs(float(packet.ask) - float(packet.bid))
                        if (packet.ask > packet.bid > 0)
                        else (float(packet.spread_points) * float(pip_size))
                    )
                    ref_p_for_spread = float(packet.ask or packet.bid or 0.0)
                    sl_dist_for_spread = abs(ref_p_for_spread - float(cand_sl)) if (ref_p_for_spread > 0 and cand_sl) else 0.0
                    if sl_dist_for_spread > 0:
                        real_spread_pct_of_sl = round((spread_price_val / sl_dist_for_spread) * 100.0, 2)
                    elif ltf_atr > 0:
                        real_spread_pct_of_sl = round((spread_price_val / (1.25 * ltf_atr)) * 100.0, 2)
                    else:
                        real_spread_pct_of_sl = round(float(packet.spread_points) * 0.01, 2)

                    prompt_context = {
                        "symbol": packet.symbol,
                        "asset_class": packet.asset_class,
                        "digits": digits,
                        "pip_size": pip_size,
                        "trade_style": scan_mode,
                        "structure_tf": trade_tf,
                        "swing_sl_floor_atr": SWING_H1_ATR_SL_FLOOR_MULT,
                        "min_h1_efficiency": MIN_H1_EFFICIENCY_RATIO,
                        "h1_efficiency": h1_struct.get("efficiency_ratio", "N/A"),
                        "h1_bos_direction": h1_struct.get("bos_direction", "NONE"),
                        "planning_tf": plan_tf,
                        "execution_tf": exec_tf,
                        "utc_timestamp": now_utc().strftime("%Y-%m-%d %H:%M:%S UTC"),
                        "scan_interval_minutes": scan_mins,
                        "active_session": packet.session_tag,
                        "rollover_blackout_status": rollover_blackout_status,
                        "bid": packet.bid,
                        "ask": packet.ask,
                        "current_spread_points": packet.spread_points,
                        "spread_pct_of_sl": real_spread_pct_of_sl,
                        "htf_atr": htf_atr,
                        "ltf_atr": ltf_atr,
                        "adr_used_pct": adr_used_pct,
                        "dealing_range_pct": dealing_range_pct,
                        "key_liquidity_levels": key_liquidity_levels,
                        "last_3_candles_anatomy": last_3_candles_anatomy,
                        "upcoming_high_impact_news": (
                            f"{packet.news_blackout.get('event_title', 'Tier-1 Event')} ({packet.news_blackout.get('blackout_reason', 'Blackout')})"
                            if packet.news_blackout.get("is_blackout")
                            else "None (No Tier-1 news in next 60m)"
                        ),
                        "open_positions_summary": open_positions_summary,
                        "active_learned_rules_json": json.dumps(active_rules, indent=2),
                        "max_spread_points": max_sp,
                        "candidate_sl": cand_sl,
                        "candidate_tp1_nearest_h1": cand_tp1,
                        "candidate_tp2_nearest_h4": cand_tp2,
                        "htf_bias_consensus": (
                            f"{consensus_for_mode(htf_state, scan_mode)} "
                            f"({packet.htf_bias_consensus.get('per_tf', {})})"
                            if getattr(packet, "htf_bias_consensus", None)
                            else "NEUTRAL"
                        ),
                        "m15_candidates_summary": (
                            f"SL={sh_t.get('sl_source', 'M15')} | TP1={sh_t.get('tp1_source', 'M15')} | "
                            f"TP2={sh_t.get('tp2_source', 'M15')} | Caps={sh_t.get('caps_applied', [])}"
                            if sh_t
                            else "M15 swings pending"
                        ),
                    }
                    # Phase 3.8: Inject token-budgeted top-K validated lessons + nearest-neighbor past trades
                    try:
                        from backend.app.ai_brain.learning.lessons_memory import get_prompt_learning_context

                        if db is not None:
                            _lctx = get_prompt_learning_context(
                                db=db,
                                symbol=packet.symbol,
                                mode=scan_mode,
                                current_features={
                                    "session": packet.session_tag,
                                    "entry_hour_utc": now_utc().hour,
                                    "weekday": now_utc().weekday(),
                                    "htf_consensus": (packet.htf_bias_consensus or {}).get("consensus", "NEUTRAL"),
                                    "spread_pct_of_sl": real_spread_pct_of_sl,
                                    "adr_used_pct": adr_used_pct,
                                    "dealing_range_pct": dealing_range_pct,
                                },
                                max_lessons=8,
                                max_neighbors=3,
                            )
                            prompt_context["validated_lessons_block"] = _lctx.get("prompt_block", "")
                    except Exception as _lerr:
                        logger.debug(f"Lessons memory prompt context note: {_lerr}")

                    dyn_system_instruction = build_supervisor_prompt(prompt_context)

                    import asyncio
                    from backend.app.core.config import settings as app_cfg
                    llm_timeout_sec = max(5.0, float(getattr(app_cfg, "LLM_REQUEST_TIMEOUT_SEC", 25.0) or 25.0))

                    for try_m in ordered_models:
                        try:
                            t0 = time.perf_counter()
                            response = await asyncio.wait_for(
                                client.aio.models.generate_content(
                                    model=try_m,
                                    contents=user_content,
                                    config=types.GenerateContentConfig(
                                        system_instruction=dyn_system_instruction,
                                        response_mime_type="application/json",
                                        response_schema=GeminiSupervisoryOutput,
                                    ),
                                ),
                                timeout=llm_timeout_sec,
                            )
                            latency_ms = int((time.perf_counter() - t0) * 1000)
                            if response and response.text:
                                chosen_model = try_m
                                break
                        except Exception as try_e:
                            last_err = try_e
                            logger.info(f"Gemini model '{try_m}' unavailable/timed out ({try_e}); attempting fallback...")

                    if response and response.text:
                        parsed = json.loads(response.text)
                        analysis_result = GeminiSupervisoryOutput(**parsed)
                    else:
                        logger.warning(f"All Gemini models exhausted ({last_err}); returning strict WAIT (never trade).")
                        analysis_result = self._safe_wait_output(
                            packet, f"Gemini decision model unavailable/timed out ({last_err})"
                        )
                except Exception as e:
                    logger.warning(f"Gemini API call failed ({e}); returning strict WAIT (never trade).")
                    analysis_result = self._safe_wait_output(packet, f"Gemini decision error ({e})")

            if analysis_result is None:
                logger.warning(
                    f"[DECISION] {packet.symbol} model={chosen_model} tokens=0 "
                    f"purpose={call_purpose or 'LIVE_SCAN'} unavailable -> WAIT (never trade)"
                )
                analysis_result = self._safe_wait_output(
                    packet, "Gemini decision model unavailable; WAIT (never trade)."
                )

            # Python Post-LLM Safeguard: if ADR > 75% on a SWING, cap TP2 = TP1 (100% exit at nearest H1 swing)
            try:
                used_pct_chk = float((getattr(packet, "short_horizon_targets", None) or {}).get("adr_used_pct") or 0.0)
                if used_pct_chk > 75.0 and (analysis_result.trade_style or "").upper() == "SWING":
                    if analysis_result.take_profit_1 is not None:
                        analysis_result.take_profit_2 = analysis_result.take_profit_1
                        analysis_result.tp2 = analysis_result.take_profit_1
                        analysis_result.trade_plan_thesis = (
                            f"[ADR-CAPPED >75%: TP2=TP1] {analysis_result.trade_plan_thesis}"
                        ).strip()
            except Exception as adr_err:
                logger.debug(f"ADR post-LLM safeguard note: {adr_err}")

            # Determine execution_status
            if analysis_result.decision.startswith("EXECUTE") or analysis_result.decision in ("PLACE_LIMIT", "STAGE_PENDING"):
                execution_status = "PLANNED"
            elif analysis_result.decision == "PRE_TRIGGER":
                execution_status = "PRE_TRIGGER"
            elif analysis_result.market_regime in ("NEWS_BLACKOUT", "NEWS_SHOCK"):
                execution_status = "NEWS_BLACKOUT"
            else:
                execution_status = "WAITING"

            # Parse upcoming setup details (supporting upcoming_setup and radar_setup)
            upcoming_dict = None
            readiness_val = 0
            bias_val = "NONE"
            if analysis_result.upcoming_setup:
                upcoming_dict = analysis_result.upcoming_setup.model_dump()
                readiness_val = analysis_result.upcoming_setup.readiness_pct
                bias_val = analysis_result.upcoming_setup.watch_bias
            elif analysis_result.radar_setup and (analysis_result.radar_setup.is_active or analysis_result.decision == "PRE_TRIGGER"):
                rs = analysis_result.radar_setup
                bias_val = "BULLISH_WATCH" if analysis_result.direction == "BUY" else ("BEARISH_WATCH" if analysis_result.direction == "SELL" else "RANGE_BOUND")
                readiness_val = 75 if analysis_result.decision == "PRE_TRIGGER" else 50
                trigger_price_val = rs.trigger_zone_price or (packet.bid if packet.bid > 0 else None)
                inval_price = rs.invalidation_price
                upcoming_dict = {
                    "watch_bias": bias_val,
                    "setup_mode": analysis_result.trade_style or "SCALP",
                    "trade_style": analysis_result.trade_style or "SCALP",
                    "planning_tf": prompt_context.get("planning_tf", "M15"),
                    "execution_tf": prompt_context.get("execution_tf", "M5"),
                    "trigger_zone": str(rs.trigger_zone_price or ""),
                    "trigger_condition": rs.trigger_condition or "",
                    "planned_entry": trigger_price_val,
                    "invalidation_price": inval_price,
                    "invalidation_level": inval_price,
                    "readiness_pct": readiness_val,
                    "expires_at": (now_utc() + timedelta(minutes=rs.expires_in_minutes or 60)).isoformat(),
                    "proximity_pct": 80.0 if analysis_result.decision == "PRE_TRIGGER" else 50.0,
                    "rr_ratio": analysis_result.net_rr_ratio or 2.0,
                    "projected_rr": analysis_result.net_rr_ratio or 2.0,
                    "planned_tp1": analysis_result.take_profit_1 or analysis_result.tp1,
                    "planned_tp2": analysis_result.take_profit_2 or analysis_result.tp2,
                    "primary_invalidation_risk": analysis_result.primary_invalidation_risk,
                    "recommended_hold_hours": analysis_result.recommended_hold_hours,
                    "alternative_horizon_plan": (
                        analysis_result.alternative_horizon_plan.model_dump()
                        if analysis_result.alternative_horizon_plan
                        else None
                    ),
                }

            # Record which of Gemini's 5 gates stopped the trade (WAIT / PRE_TRIGGER only)
            wait_gate_key: Optional[str] = None
            wait_gate_reason: Optional[str] = None
            if not (analysis_result.decision.startswith("EXECUTE") or analysis_result.decision in ("PLACE_LIMIT", "STAGE_PENDING")):
                wait_gate_key, wait_gate_reason = extract_wait_gate(analysis_result.gate_audit)

            # Create Report Entity
            report = GeminiAnalysisReport(
                wait_gate=wait_gate_key,
                wait_gate_reason=wait_gate_reason,
                account_type=account_type.upper(),
                symbol=packet.symbol,
                scanned_at_utc=now_utc(),
                market_regime=analysis_result.market_regime,
                decision=analysis_result.decision,
                recommended_mode=analysis_result.recommended_mode,
                confidence=Decimal(str(round(analysis_result.confidence, 2))),
                entry_price=Decimal(str(round(analysis_result.entry_price, 6))) if analysis_result.entry_price else None,
                stop_loss=Decimal(str(round(analysis_result.stop_loss, 6))) if analysis_result.stop_loss else None,
                tp1=Decimal(str(round(analysis_result.tp1, 6))) if analysis_result.tp1 else None,
                tp2=Decimal(str(round(analysis_result.tp2, 6))) if analysis_result.tp2 else None,
                news_summary=analysis_result.news_and_macro_summary,
                thesis_text=analysis_result.trade_plan_thesis,
                execution_status=execution_status,
                upcoming_setup_json=json.dumps(upcoming_dict) if upcoming_dict else None,
                readiness_pct=readiness_val,
                watch_bias=bias_val,
                raw_snapshot_json=json.dumps({
                    "packet": packet.to_dict(),
                    "output": analysis_result.model_dump(),
                }),
            )

            # Persist report using fresh or existing session
            close_save_db = False
            if db is None or close_initial_db:
                save_db = SessionLocal()
                close_save_db = True
            else:
                save_db = db

            try:
                save_db.add(report)
                save_db.commit()
                save_db.refresh(report)
                if close_save_db:
                    save_db.expunge(report)

                # Record token usage ledger if response returned
                if response is not None:
                    try:
                        ledger = record_gemini_usage(
                            db=save_db,
                            model_id=chosen_model,
                            call_purpose=call_purpose or "LIVE_SCAN",
                            response=response,
                            latency_ms=latency_ms,
                            symbol=packet.symbol,
                            account_type=account_type,
                            report_id=report.id,
                            http_status=200,
                        )
                        logger.info(
                            f"[DECISION] {packet.symbol} model={chosen_model} "
                            f"tokens={int(getattr(ledger, 'total_tokens', 0) or 0)} "
                            f"latency={latency_ms}ms purpose={call_purpose or 'LIVE_SCAN'} "
                            f"decision={report.decision}"
                        )
                    except Exception as ex_usage:
                        logger.warning(f"Failed to record usage ledger: {ex_usage}")
            finally:
                if close_save_db:
                    save_db.close()

            # Store in pre-trigger radar cache
            if upcoming_dict:
                cache_manager.store_radar_setup(
                    packet.symbol,
                    upcoming_dict,
                    upcoming_dict.get("trade_style", "SCALP"),
                )

            # Broadcast over WebSocket
            report_dict = {
                "type": "AI_REPORT",
                "id": report.id,
                "symbol": report.symbol,
                "account_type": report.account_type,
                "market_regime": report.market_regime,
                "decision": report.decision,
                "recommended_mode": report.recommended_mode,
                "confidence": float(report.confidence),
                "entry_price": float(report.entry_price) if report.entry_price else None,
                "stop_loss": float(report.stop_loss) if report.stop_loss else None,
                "tp1": float(report.tp1) if report.tp1 else None,
                "tp2": float(report.tp2) if report.tp2 else None,
                "news_summary": report.news_summary,
                "thesis_text": report.thesis_text,
                "execution_status": report.execution_status,
                "readiness_pct": readiness_val,
                "watch_bias": bias_val,
                "upcoming_setup": upcoming_dict,
                "scanned_at_ist": to_ist_str(report.scanned_at_utc),
            }
            await manager.broadcast(report_dict)

            return report
        except Exception as e:
            logger.error(f"Error in analyze_pair for {packet.symbol}: {e}", exc_info=True)
            raise

    def get_rendered_supervisor_prompt(self, symbol: str = "GOLD#", db: Optional[Session] = None) -> str:
        """Render the complete institutional system prompt with active symbol context for UI preview."""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            st = db.query(AppSettings).filter_by(id=1).first()
            pair = db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == symbol) | (TradingPairBot.symbol == f"{symbol}#")
            ).first()
            active_rules = self.get_active_rules(symbol, db=db)
            spec = get_symbol_spec(symbol)

            digits = spec.digits if spec else (pair.digits if pair else 2)
            pip_size = spec.tick_size if spec else 0.01

            context = {
                "symbol": symbol,
                "asset_class": (spec.asset_class if spec else (pair.asset_class if pair else "COMMODITIES")),
                "digits": digits,
                "pip_size": pip_size,
                "trade_style": "SCALP",
                "planning_tf": getattr(st, "scalp_planning_tf", "M15"),
                "execution_tf": getattr(st, "scalp_execution_tf", "M5"),
                "utc_timestamp": now_utc().strftime("%Y-%m-%d %H:%M:%S UTC"),
                "scan_interval_minutes": max(1, (st.global_scan_interval_sec if st else 300) // 60),
                "active_session": "LONDON_OPEN",
                "bid": 2650.50 if "GOLD" in symbol else (91500.0 if "BTC" in symbol else 1.0850),
                "ask": 2650.70 if "GOLD" in symbol else (91520.0 if "BTC" in symbol else 1.0852),
                "current_spread_points": pair.max_spread_points if pair else 80,
                "spread_pct_of_sl": 5.5,
                "htf_atr": 1.25 if digits == 2 else 0.0015,
                "ltf_atr": 0.45 if digits == 2 else 0.0005,
                "adr_used_pct": 45.0,
                "upcoming_high_impact_news": "None (No Tier-1 news in next 60m)",
                "open_positions_summary": "None (Zero Exposure)",
                "active_learned_rules_json": json.dumps(active_rules, indent=2),
                "max_spread_points": pair.max_spread_points if pair else 80,
            }
            return build_supervisor_prompt(context)
        finally:
            if close_db:
                db.close()

    async def review_open_position_reversal(
        self,
        symbol: str,
        direction: str,
        current_r: float,
        peak_r: float,
        reversal_reason: str,
        last_bar_high: float,
        last_bar_low: float,
        atr_val: float,
        digits: int = 2,
        db: Optional[Session] = None,
        use_ai: bool = True,
    ) -> Dict[str, Any]:
        """
        Lightweight Gemini + deterministic position reversal review triggered ONLY when
        a profitable open trade (>= +0.55R) fires a confirmed LTF MSS or Liquidity Sweep reversal.
        Returns: {"decision": "CLOSE_PROFIT_NOW" | "HOLD_WITH_TIGHT_SL", "tight_sl": float, "reason": str}
        """
        is_buy = direction.upper() == "BUY"
        tight_sl = round(
            (last_bar_low - 0.15 * atr_val) if is_buy else (last_bar_high + 0.15 * atr_val),
            digits,
        )

        client, model_name = self.get_client(db) if use_ai else (None, self._model_name)
        if not client:
            should_close = ("MSS" in reversal_reason.upper() and current_r >= 0.65) or (
                peak_r >= 0.85 and (peak_r - current_r) >= 0.25
            )
            return {
                "decision": "CLOSE_PROFIT_NOW" if should_close else "HOLD_WITH_TIGHT_SL",
                "tight_sl": tight_sl,
                "reason": f"Deterministic Reversal Review: {reversal_reason}",
            }

        try:
            prompt = (
                f"You are supervising a LIVE profitable {direction} position on {symbol}.\n"
                f"Current R: +{current_r:.2f}R | Peak HWM R: +{peak_r:.2f}R\n"
                f"Reversal Signal Detected: {reversal_reason}\n"
                f"Decide strictly whether to CLOSE_PROFIT_NOW (bank profit immediately) or "
                f"HOLD_WITH_TIGHT_SL (tighten SL to {tight_sl}).\n"
                f'Respond ONLY with JSON: {{"decision": "CLOSE_PROFIT_NOW" | "HOLD_WITH_TIGHT_SL", "reason": "short explanation"}}'
            )
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.1,
                    response_mime_type="application/json",
                ),
            )
            parsed = json.loads((response.text or "{}").strip())
            dec = parsed.get("decision", "HOLD_WITH_TIGHT_SL")
            if dec not in ("CLOSE_PROFIT_NOW", "HOLD_WITH_TIGHT_SL"):
                dec = "HOLD_WITH_TIGHT_SL"
            return {
                "decision": dec,
                "tight_sl": tight_sl,
                "reason": parsed.get("reason", reversal_reason),
            }
        except Exception as e:
            logger.debug(f"Gemini reversal review fallback for {symbol}: {e}")
            should_close = ("MSS" in reversal_reason.upper() and current_r >= 0.65)
            return {
                "decision": "CLOSE_PROFIT_NOW" if should_close else "HOLD_WITH_TIGHT_SL",
                "tight_sl": tight_sl,
                "reason": f"Fallback Reversal Review: {reversal_reason}",
            }


gemini_supervisor = GeminiSupervisor()
