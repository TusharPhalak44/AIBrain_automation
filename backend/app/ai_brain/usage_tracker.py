"""Gemini API Token & Cost Accounting Engine."""

from decimal import Decimal
import logging
from typing import Any, Dict, Optional, Tuple
from sqlalchemy.orm import Session
from backend.app.core.clock_sync import to_ist_str, now_utc
from backend.app.db.models import GeminiModelRateCard, GeminiUsageLedger, AppSettings
from backend.app.db.session import SessionLocal

logger = logging.getLogger(__name__)

# Default fallback rates per 1,000,000 tokens in USD
DEFAULT_RATES: Dict[str, Tuple[Decimal, Decimal, Decimal, bool]] = {
    # model_id: (input_rate, output_rate, cached_rate, is_free_tier_eligible)
    "gemini-3.8-flash": (Decimal("0.75"), Decimal("3.75"), Decimal("0.075"), True),
    "gemini-3.6-flash": (Decimal("0.50"), Decimal("3.00"), Decimal("0.05"), True),
    "gemini-3.5-flash": (Decimal("0.35"), Decimal("2.50"), Decimal("0.035"), True),
    "gemini-3-flash-preview": (Decimal("0.50"), Decimal("3.00"), Decimal("0.05"), True),
    "gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("2.50"), Decimal("0.03"), True),
    "gemini-3.1-pro-preview": (Decimal("2.00"), Decimal("12.00"), Decimal("0.20"), False),
    "gemini-4-argon": (Decimal("2.00"), Decimal("10.00"), Decimal("0.10"), False),
}


def get_model_rate_card(model_id: str, db: Optional[Session] = None) -> Tuple[Decimal, Decimal, Decimal, bool]:
    """Retrieve rate card for model_id from database or hardcoded defaults."""
    clean_id = model_id.replace("models/", "").strip()
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True
    try:
        rc = db.query(GeminiModelRateCard).filter_by(model_id=clean_id).first()
        if rc:
            return (
                Decimal(str(rc.input_per_1m_usd)),
                Decimal(str(rc.output_per_1m_usd)),
                Decimal(str(rc.cached_per_1m_usd)),
                bool(rc.is_free_tier_eligible),
            )
    except Exception as e:
        logger.debug(f"Could not load rate card from DB: {e}")
    finally:
        if close_db:
            db.close()

    # Fallback to default rates or standard flash rates
    if clean_id in DEFAULT_RATES:
        return DEFAULT_RATES[clean_id]
    for key, val in DEFAULT_RATES.items():
        if key in clean_id or clean_id in key:
            return val
    # Generic baseline
    return (Decimal("0.75"), Decimal("3.75"), Decimal("0.075"), True)


def calculate_cost(
    prompt_tokens: int,
    output_tokens: int,
    thinking_tokens: int,
    cached_tokens: int,
    input_rate: Decimal,
    output_rate: Decimal,
    cached_rate: Decimal,
) -> Decimal:
    """Exact USD cost calculation according to Google Gemini pricing formulas."""
    uncached_prompt = max(0, prompt_tokens - cached_tokens)
    input_cost = (Decimal(str(uncached_prompt)) / Decimal("1000000.0")) * input_rate
    cached_cost = (Decimal(str(cached_tokens)) / Decimal("1000000.0")) * cached_rate
    output_cost = (Decimal(str(output_tokens + thinking_tokens)) / Decimal("1000000.0")) * output_rate
    total = input_cost + cached_cost + output_cost
    return total.quantize(Decimal("0.000001"))


def record_gemini_usage(
    db: Optional[Session],
    model_id: str,
    call_purpose: str,  # LIVE_SCAN, MANUAL_SCAN, SL_FORENSICS, RULE_VALIDATION, KEY_TEST
    response: Any,
    latency_ms: int = 0,
    symbol: str = "GLOBAL",
    account_type: str = "DEMO",
    report_id: Optional[int] = None,
    http_status: int = 200,
    force_free_tier: Optional[bool] = None,
) -> Optional[GeminiUsageLedger]:
    """Capture token usage metadata from Gemini API response and persist in GeminiUsageLedger."""
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True

    try:
        clean_model = model_id.replace("models/", "").strip()
        in_r, out_r, c_r, free_elig = get_model_rate_card(clean_model, db=db)

        # Extract tokens from usage_metadata (official google-genai response object)
        prompt_tokens = 0
        output_tokens = 0
        thinking_tokens = 0
        cached_tokens = 0
        total_tokens = 0

        if hasattr(response, "usage_metadata") and response.usage_metadata is not None:
            um = response.usage_metadata
            prompt_tokens = int(getattr(um, "prompt_token_count", 0) or 0)
            output_tokens = int(getattr(um, "candidates_token_count", 0) or 0)
            thinking_tokens = int(getattr(um, "thoughts_token_count", 0) or 0)
            cached_tokens = int(getattr(um, "cached_content_token_count", 0) or 0)
            total_tokens = int(getattr(um, "total_token_count", 0) or (prompt_tokens + output_tokens + thinking_tokens))
        elif isinstance(response, dict):
            # Dict fallback if mock or dict response
            prompt_tokens = int(response.get("prompt_token_count", response.get("prompt_tokens", 0)))
            output_tokens = int(response.get("candidates_token_count", response.get("output_tokens", 0)))
            thinking_tokens = int(response.get("thoughts_token_count", response.get("thinking_tokens", 0)))
            cached_tokens = int(response.get("cached_content_token_count", response.get("cached_tokens", 0)))
            total_tokens = int(response.get("total_token_count", response.get("total_tokens", prompt_tokens + output_tokens + thinking_tokens)))

        # Determine billing tier
        is_free_tier = False
        if force_free_tier is not None:
            is_free_tier = force_free_tier
        else:
            st = db.query(AppSettings).filter_by(id=1).first()
            if st and st.gemini_use_free_tier and free_elig:
                is_free_tier = True

        billing_tier = "FREE" if is_free_tier else "PAID"

        # Compute calculated cost
        actual_cost = calculate_cost(
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            thinking_tokens=thinking_tokens,
            cached_tokens=cached_tokens,
            input_rate=in_r,
            output_rate=out_r,
            cached_rate=c_r,
        )

        cost_to_record = Decimal("0.000000") if is_free_tier else actual_cost

        utc_now = now_utc()
        # Format IST date as YYYY-MM-DD
        ist_date = to_ist_str(utc_now, fmt="%Y-%m-%d")

        ledger_entry = GeminiUsageLedger(
            created_at_utc=utc_now,
            ist_date=ist_date,
            account_type=account_type.upper(),
            symbol=symbol,
            model_id=clean_model,
            call_purpose=call_purpose,
            billing_tier=billing_tier,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            thinking_tokens=thinking_tokens,
            cached_tokens=cached_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=cost_to_record,
            latency_ms=latency_ms,
            http_status=http_status,
            report_id=report_id,
        )
        db.add(ledger_entry)
        db.commit()
        db.refresh(ledger_entry)
        logger.info(
            f"Logged Gemini usage #{ledger_entry.id} ({clean_model} for {call_purpose}): "
            f"{total_tokens} tokens, ${cost_to_record} ({billing_tier})"
        )
        return ledger_entry
    except Exception as e:
        logger.error(f"Failed to record Gemini usage in ledger: {e}", exc_info=True)
        return None
    finally:
        if close_db:
            db.close()


def get_daily_llm_usage(
    db: Optional[Session] = None,
    now_dt: Optional[Any] = None,
) -> Dict[str, Any]:
    """Aggregate today's (UTC) Gemini token & USD cost usage across all models & purposes."""
    from datetime import timezone
    from backend.app.core.config import settings

    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True
    try:
        ref = now_dt or now_utc()
        if getattr(ref, "tzinfo", None) is None:
            ref = ref.replace(tzinfo=timezone.utc)
        day_start = ref.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = (
            db.query(GeminiUsageLedger)
            .filter(GeminiUsageLedger.created_at_utc >= day_start)
            .all()
        )
        total_calls = len(rows)
        prompt_t = sum(int(r.prompt_tokens or 0) for r in rows)
        output_t = sum(int(r.output_tokens or 0) for r in rows)
        total_t = sum(int(r.total_tokens or 0) for r in rows)
        total_cost = sum(float(r.estimated_cost_usd or 0.0) for r in rows)

        by_model: Dict[str, Dict[str, Any]] = {}
        radar_tokens_today = 0
        screen_tokens_today = 0
        decision_tokens_today = 0
        radar_purposes = {"LIVE_SCAN", "MANUAL_SCAN", "SCREEN_SCAN", "DECISION_SCAN", "SHADOW_SCAN"}
        for r in rows:
            m = str(r.model_id or "unknown")
            ent = by_model.setdefault(
                m,
                {"calls": 0, "prompt_tokens": 0, "output_tokens": 0, "total_tokens": 0, "estimated_cost_usd": 0.0},
            )
            t_tok = int(r.total_tokens or 0)
            ent["calls"] += 1
            ent["prompt_tokens"] += int(r.prompt_tokens or 0)
            ent["output_tokens"] += int(r.output_tokens or 0)
            ent["total_tokens"] += t_tok
            ent["estimated_cost_usd"] = round(ent["estimated_cost_usd"] + float(r.estimated_cost_usd or 0.0), 6)
            purpose = str(r.call_purpose or "").upper()
            if purpose in radar_purposes:
                radar_tokens_today += t_tok
            if purpose == "SCREEN_SCAN":
                screen_tokens_today += t_tok
            elif purpose in {"DECISION_SCAN", "LIVE_SCAN", "MANUAL_SCAN", "STRATEGY_RESEARCH"} or "RESEARCH" in purpose:
                decision_tokens_today += t_tok

        st = db.query(AppSettings).filter_by(id=1).first()
        screen_model_cfg = (getattr(st, "gemini_screen_model", None) or "gemini-3.5-flash").strip() if st else "gemini-3.5-flash"
        decision_model_cfg = (
            getattr(st, "gemini_decision_model", None)
            or getattr(st, "gemini_live_model", None)
            or "gemini-3.8-flash"
        ).strip() if st else "gemini-3.8-flash"

        return {
            "date_utc": day_start.strftime("%Y-%m-%d"),
            "calls": total_calls,
            "prompt_tokens": prompt_t,
            "output_tokens": output_t,
            "total_tokens": total_t,
            "radar_tokens_today": radar_tokens_today,
            "screen_tokens_today": screen_tokens_today,
            "decision_tokens_today": decision_tokens_today,
            "radar_daily_token_budget": int(getattr(st, "radar_daily_token_budget", 1500000) or 1500000) if st else 1500000,
            "screen_daily_token_budget": int(getattr(st, "screen_daily_token_budget", 500000) or 500000) if st else 500000,
            "decision_daily_token_budget": int(getattr(st, "decision_daily_token_budget", 1000000) or 1000000) if st else 1000000,
            "screen_model": screen_model_cfg,
            "decision_model": decision_model_cfg,
            "estimated_cost_usd": round(total_cost, 6),
            "by_model": by_model,
            "llm_fast_model": settings.LLM_FAST_MODEL,
            "llm_reasoning_model": settings.LLM_REASONING_MODEL,
        }
    finally:
        if close_db:
            db.close()


def get_daily_radar_tokens(db: Optional[Session] = None) -> int:
    """Return total radar tokens consumed today (UTC)."""
    usage = get_daily_llm_usage(db=db)
    return int(usage.get("radar_tokens_today", 0) or 0)


