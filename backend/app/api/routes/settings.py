"""Application Settings and Configuration Routes."""

from decimal import Decimal
import time
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from google import genai

from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.core.crypto_vault import crypto_vault
from backend.app.db.models import AppSettings
from backend.app.db.session import get_db
from backend.app.ai_brain.gemini_supervisor import (
    build_gemini_client,
    gemini_supervisor,
    sanitize_gemini_api_key,
)
from backend.app.ai_brain.usage_tracker import record_gemini_usage

router = APIRouter(prefix="/settings", tags=["Application Settings"])


class SettingsUpdateSchema(BaseModel):
    execution_mode: Optional[str] = Field(None, description="AUTO, COPILOT, MONITOR, HALTED")
    gemini_api_key: Optional[str] = Field(None, description="Plain Gemini API Key (or bullet masked)")
    gemini_live_model: Optional[str] = None
    gemini_forensic_model: Optional[str] = None
    global_scan_interval_sec: Optional[int] = None
    scalp_risk_pct: Optional[float] = None
    swing_risk_pct: Optional[float] = None
    max_margin_usage_pct: Optional[float] = None
    daily_dd_limit_pct: Optional[float] = None
    weekly_dd_limit_pct: Optional[float] = None
    monthly_dd_limit_pct: Optional[float] = None
    max_total_open_risk_pct: Optional[float] = None
    consecutive_loss_pause_hours: Optional[int] = None
    ea_heartbeat_timeout_sec: Optional[int] = None
    live_small_risk_pct: Optional[float] = None
    telegram_enabled: Optional[bool] = None
    telegram_bot_token: Optional[str] = None
    telegram_bot_username: Optional[str] = None
    telegram_admin_chat_id: Optional[str] = None
    display_timezone: Optional[str] = None
    broker_tz_offset_sec: Optional[int] = None
    gemini_use_free_tier: Optional[bool] = None
    paper_trading_enabled: Optional[bool] = None
    max_dollar_risk_per_trade: Optional[float] = None
    micro_account_equity_threshold: Optional[float] = None
    micro_account_max_risk_pct: Optional[float] = None
    copilot_staging_ttl_min: Optional[int] = None
    kill_switch_mt5_disconnect_sec: Optional[int] = None
    kill_switch_max_consecutive_losses: Optional[int] = None
    htf_bias_tfs: Optional[list[str]] = None
    structure_tf: Optional[str] = None
    entry_tf: Optional[str] = None
    m15_tp2_atr_cap_mult: Optional[float] = None
    sl_mode_scalp: Optional[str] = None
    sl_mode_swing: Optional[str] = None
    scalp_swing_policy: Optional[str] = None
    arbiter_dedupe_bars: Optional[int] = None
    arbiter_conflict_margin: Optional[float] = None
    max_net_currency_exposure: Optional[int] = None
    max_total_open_risk_r: Optional[float] = None
    max_total_open_risk_usd: Optional[float] = None


class TestGeminiKeySchema(BaseModel):
    api_key: Optional[str] = None
    model: Optional[str] = "gemini-3.8-flash"


def _serialize_settings(st: AppSettings) -> Dict[str, Any]:
    gemini_plain = crypto_vault.decrypt_secret(st.gemini_api_key_enc) if st.gemini_api_key_enc else ""
    tg_plain = crypto_vault.decrypt_secret(st.telegram_bot_token_enc) if st.telegram_bot_token_enc else ""

    return {
        "id": st.id,
        "active_account_type": st.active_account_type,
        "execution_mode": st.execution_mode,
        "gemini_api_key_masked": crypto_vault.mask_secret(gemini_plain) if gemini_plain else "",
        "has_gemini_api_key": bool(gemini_plain),
        "gemini_live_model": st.gemini_live_model,
        "gemini_forensic_model": st.gemini_forensic_model,
        "global_scan_interval_sec": st.global_scan_interval_sec,
        "scalp_risk_pct": float(st.scalp_risk_pct),
        "swing_risk_pct": float(st.swing_risk_pct),
        "max_margin_usage_pct": float(st.max_margin_usage_pct),
        "daily_dd_limit_pct": float(st.daily_dd_limit_pct),
        "weekly_dd_limit_pct": float(st.weekly_dd_limit_pct),
        "monthly_dd_limit_pct": float(getattr(st, "monthly_dd_limit_pct", 8.0) or 8.0),
        "max_total_open_risk_pct": float(getattr(st, "max_total_open_risk_pct", 2.0) or 2.0),
        "consecutive_loss_pause_hours": int(getattr(st, "consecutive_loss_pause_hours", 4) or 4),
        "ea_heartbeat_timeout_sec": int(getattr(st, "ea_heartbeat_timeout_sec", 120) or 120),
        "live_small_risk_pct": float(getattr(st, "live_small_risk_pct", 0.10) or 0.10),
        "telegram_enabled": st.telegram_enabled,
        "telegram_bot_token_masked": crypto_vault.mask_secret(tg_plain) if tg_plain else "",
        "has_telegram_bot_token": bool(tg_plain),
        "telegram_bot_username": st.telegram_bot_username,
        "telegram_admin_chat_id": st.telegram_admin_chat_id,
        "display_timezone": st.display_timezone,
        "broker_tz_offset_sec": st.broker_tz_offset_sec,
        "gemini_use_free_tier": bool(getattr(st, "gemini_use_free_tier", False)),
        "paper_trading_enabled": bool(getattr(st, "paper_trading_enabled", False)),
        "max_dollar_risk_per_trade": float(getattr(st, "max_dollar_risk_per_trade", 50.0) or 50.0),
        "micro_account_equity_threshold": float(getattr(st, "micro_account_equity_threshold", 250.0) or 250.0),
        "micro_account_max_risk_pct": float(getattr(st, "micro_account_max_risk_pct", 5.0) or 5.0),
        "copilot_staging_ttl_min": int(getattr(st, "copilot_staging_ttl_min", 30) or 30),
        "kill_switch_mt5_disconnect_sec": int(getattr(st, "kill_switch_mt5_disconnect_sec", 120) or 120),
        "kill_switch_max_consecutive_losses": int(getattr(st, "kill_switch_max_consecutive_losses", 4) or 4),
        "htf_bias_tfs": __import__("json").loads(getattr(st, "htf_bias_tfs_json", '["H4","H2","H1"]') or '["H4","H2","H1"]'),
        "structure_tf": getattr(st, "structure_tf", "M15") or "M15",
        "entry_tf": getattr(st, "entry_tf", "M1") or "M1",
        "m15_tp2_atr_cap_mult": float(getattr(st, "m15_tp2_atr_cap_mult", 6.0) or 6.0),
        "sl_mode_scalp": getattr(st, "sl_mode_scalp", "M15_STRUCTURE") or "M15_STRUCTURE",
        "sl_mode_swing": getattr(st, "sl_mode_swing", "M15_STRUCTURE") or "M15_STRUCTURE",
        "scalp_swing_policy": getattr(st, "scalp_swing_policy", "SWING_OWNS_DIRECTION") or "SWING_OWNS_DIRECTION",
        "arbiter_dedupe_bars": int(getattr(st, "arbiter_dedupe_bars", 2) or 2),
        "arbiter_conflict_margin": float(getattr(st, "arbiter_conflict_margin", 0.20) or 0.20),
        "max_net_currency_exposure": int(getattr(st, "max_net_currency_exposure", 2) or 2),
        "max_total_open_risk_r": float(getattr(st, "max_total_open_risk_r", 5.0) or 5.0),
        "max_total_open_risk_usd": float(getattr(st, "max_total_open_risk_usd", 250.0) or 250.0),
        "active_db_target": getattr(st, "active_db_target", "LOCAL_XAMPP"),
        "remote_db_host": getattr(st, "remote_db_host", None),
        "remote_db_port": getattr(st, "remote_db_port", 3306),
        "remote_db_user": getattr(st, "remote_db_user", None),
        "remote_db_name": getattr(st, "remote_db_name", None),
        "updated_at_utc": st.updated_at_utc.isoformat() if st.updated_at_utc else None,
        "updated_at_ist": to_ist_str(st.updated_at_utc) if st.updated_at_utc else "-",
    }


@router.get("")
def get_settings(db: Session = Depends(get_db)):
    """Fetch singleton application settings with masked secrets."""
    st = db.query(AppSettings).filter_by(id=1).first()
    if not st:
        st = AppSettings(id=1, execution_mode="COPILOT")
        db.add(st)
        db.commit()
        db.refresh(st)

    return _serialize_settings(st)


def _apply_settings_update(payload: SettingsUpdateSchema, db: Session) -> AppSettings:
    st = db.query(AppSettings).filter_by(id=1).first()
    if not st:
        st = AppSettings(id=1, execution_mode="COPILOT")
        db.add(st)
        db.commit()

    if payload.execution_mode is not None and payload.execution_mode.strip():
        mode_u = payload.execution_mode.strip().upper()
        if mode_u not in ("AUTO", "COPILOT", "MONITOR", "HALTED"):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid execution_mode '{mode_u}'. Must be AUTO, COPILOT, MONITOR, or HALTED.",
            )
        st.execution_mode = mode_u
    if payload.gemini_live_model is not None and payload.gemini_live_model.strip():
        st.gemini_live_model = payload.gemini_live_model.strip()
    if payload.gemini_forensic_model is not None and payload.gemini_forensic_model.strip():
        st.gemini_forensic_model = payload.gemini_forensic_model.strip()
    if payload.global_scan_interval_sec is not None:
        st.global_scan_interval_sec = payload.global_scan_interval_sec
    if payload.scalp_risk_pct is not None:
        st.scalp_risk_pct = Decimal(str(payload.scalp_risk_pct))
    if payload.swing_risk_pct is not None:
        st.swing_risk_pct = Decimal(str(payload.swing_risk_pct))
    if payload.max_margin_usage_pct is not None:
        st.max_margin_usage_pct = Decimal(str(payload.max_margin_usage_pct))
    if payload.daily_dd_limit_pct is not None:
        st.daily_dd_limit_pct = Decimal(str(payload.daily_dd_limit_pct))
    if payload.weekly_dd_limit_pct is not None:
        st.weekly_dd_limit_pct = Decimal(str(payload.weekly_dd_limit_pct))
    if payload.monthly_dd_limit_pct is not None:
        st.monthly_dd_limit_pct = Decimal(str(max(1.0, float(payload.monthly_dd_limit_pct))))
    if payload.max_total_open_risk_pct is not None:
        st.max_total_open_risk_pct = Decimal(str(max(0.25, float(payload.max_total_open_risk_pct))))
    if payload.consecutive_loss_pause_hours is not None:
        st.consecutive_loss_pause_hours = max(1, int(payload.consecutive_loss_pause_hours))
    if payload.ea_heartbeat_timeout_sec is not None:
        st.ea_heartbeat_timeout_sec = max(30, int(payload.ea_heartbeat_timeout_sec))
    if payload.live_small_risk_pct is not None:
        st.live_small_risk_pct = Decimal(str(max(0.01, min(1.0, float(payload.live_small_risk_pct)))))
    if payload.telegram_enabled is not None:
        st.telegram_enabled = payload.telegram_enabled
    if payload.telegram_bot_username is not None:
        st.telegram_bot_username = payload.telegram_bot_username.strip().lstrip("@")
    if payload.telegram_admin_chat_id is not None:
        clean_chat = payload.telegram_admin_chat_id.strip()
        if clean_chat:
            from backend.app.ai_brain.telegram_notifier import validate_telegram_chat_id
            err = validate_telegram_chat_id(clean_chat, st.telegram_bot_username or "")
            if err:
                raise HTTPException(status_code=400, detail=err)
            st.telegram_admin_chat_id = clean_chat
        else:
            st.telegram_admin_chat_id = None
    if payload.display_timezone is not None:
        st.display_timezone = payload.display_timezone.strip()
    if payload.broker_tz_offset_sec is not None:
        st.broker_tz_offset_sec = payload.broker_tz_offset_sec
    if payload.gemini_use_free_tier is not None:
        st.gemini_use_free_tier = payload.gemini_use_free_tier
    if payload.paper_trading_enabled is not None:
        st.paper_trading_enabled = payload.paper_trading_enabled
    if payload.max_dollar_risk_per_trade is not None:
        st.max_dollar_risk_per_trade = Decimal(str(payload.max_dollar_risk_per_trade))
    if payload.micro_account_equity_threshold is not None:
        st.micro_account_equity_threshold = Decimal(str(payload.micro_account_equity_threshold))
    if payload.micro_account_max_risk_pct is not None:
        st.micro_account_max_risk_pct = Decimal(str(payload.micro_account_max_risk_pct))
    if payload.copilot_staging_ttl_min is not None:
        st.copilot_staging_ttl_min = max(1, int(payload.copilot_staging_ttl_min))
    if payload.kill_switch_mt5_disconnect_sec is not None:
        st.kill_switch_mt5_disconnect_sec = max(10, int(payload.kill_switch_mt5_disconnect_sec))
    if payload.kill_switch_max_consecutive_losses is not None:
        st.kill_switch_max_consecutive_losses = max(1, int(payload.kill_switch_max_consecutive_losses))
    if payload.htf_bias_tfs is not None:
        st.htf_bias_tfs_json = __import__("json").dumps([str(tf).upper() for tf in payload.htf_bias_tfs])
    if payload.structure_tf is not None and payload.structure_tf.strip():
        st.structure_tf = payload.structure_tf.strip().upper()
    if payload.entry_tf is not None and payload.entry_tf.strip():
        st.entry_tf = payload.entry_tf.strip().upper()
    if payload.m15_tp2_atr_cap_mult is not None:
        st.m15_tp2_atr_cap_mult = Decimal(str(max(1.0, float(payload.m15_tp2_atr_cap_mult))))
    if payload.sl_mode_scalp is not None and payload.sl_mode_scalp.strip():
        sm = payload.sl_mode_scalp.strip().upper()
        if sm not in ("M15_STRUCTURE", "M5_ATR", "M1_SWEEP"):
            raise HTTPException(status_code=400, detail=f"Invalid sl_mode_scalp '{sm}'.")
        st.sl_mode_scalp = sm
    if payload.sl_mode_swing is not None and payload.sl_mode_swing.strip():
        sm = payload.sl_mode_swing.strip().upper()
        if sm not in ("M15_STRUCTURE", "M5_ATR", "M1_SWEEP"):
            raise HTTPException(status_code=400, detail=f"Invalid sl_mode_swing '{sm}'.")
        st.sl_mode_swing = sm
    if payload.scalp_swing_policy is not None and payload.scalp_swing_policy.strip():
        pol = payload.scalp_swing_policy.strip().upper()
        if pol not in ("SWING_OWNS_DIRECTION", "ALLOW_INDEPENDENT", "SWING_ONLY"):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid scalp_swing_policy '{pol}'. Must be SWING_OWNS_DIRECTION, ALLOW_INDEPENDENT, or SWING_ONLY.",
            )
        st.scalp_swing_policy = pol
    if payload.arbiter_dedupe_bars is not None:
        st.arbiter_dedupe_bars = max(0, int(payload.arbiter_dedupe_bars))
    if payload.arbiter_conflict_margin is not None:
        st.arbiter_conflict_margin = Decimal(str(max(0.0, min(1.0, float(payload.arbiter_conflict_margin)))))
    if payload.max_net_currency_exposure is not None:
        st.max_net_currency_exposure = max(1, int(payload.max_net_currency_exposure))
    if payload.max_total_open_risk_r is not None:
        st.max_total_open_risk_r = Decimal(str(max(0.5, float(payload.max_total_open_risk_r))))
    if payload.max_total_open_risk_usd is not None:
        st.max_total_open_risk_usd = Decimal(str(max(5.0, float(payload.max_total_open_risk_usd))))

    # Secret encryption with bullet mask protection & key sanitization
    if payload.gemini_api_key is not None and payload.gemini_api_key.strip():
        raw_in = payload.gemini_api_key.strip()
        if not crypto_vault.is_masked_value(raw_in) and raw_in != "••••••••":
            clean_key = sanitize_gemini_api_key(raw_in)
            if clean_key:
                st.gemini_api_key_enc = crypto_vault.encrypt_secret(clean_key)
                gemini_supervisor.reload_client()

    if payload.telegram_bot_token is not None and payload.telegram_bot_token.strip():
        clean_token = payload.telegram_bot_token.strip()
        if not crypto_vault.is_masked_value(clean_token) and clean_token != "••••••••":
            st.telegram_bot_token_enc = crypto_vault.encrypt_secret(clean_token)

    st.updated_at_utc = now_utc()
    db.commit()
    return st


@router.put("")
@router.post("")
def update_settings(payload: SettingsUpdateSchema, db: Session = Depends(get_db)):
    """Update settings while guaranteeing that masked values NEVER overwrite encrypted secrets."""
    st = _apply_settings_update(payload, db)
    serialized = _serialize_settings(st)
    return {
        "status": "SUCCESS",
        "message": "Settings updated successfully",
        "settings": serialized,
        **serialized,
    }


@router.get("/gemini-models")
def list_gemini_models(db: Session = Depends(get_db)):
    """List available Gemini 3.x models for the configured API key with recommended defaults."""
    st = db.query(AppSettings).filter_by(id=1).first()
    default_models = [
        {"id": "gemini-3.8-flash", "display_name": "gemini-3.8-flash (Recommended: Low Latency Live Scanner - Free & Paid)"},
        {"id": "gemini-3.5-flash-lite", "display_name": "gemini-3.5-flash-lite (Ultra-Low Latency - Free & Paid)"},
        {"id": "gemini-3.6-flash", "display_name": "gemini-3.6-flash (Fast Multimodal - Free & Paid)"},
        {"id": "gemini-3-flash-preview", "display_name": "gemini-3-flash-preview (Gemini 3 Preview - Free Tier Safe)"},
        {"id": "gemini-3.1-pro-preview", "display_name": "gemini-3.1-pro-preview (Paid Billing Tier Only: Deep Reasoning)"},
    ]

    if not st or not st.gemini_api_key_enc:
        return {"status": "SUCCESS", "models": default_models}

    try:
        key = sanitize_gemini_api_key(crypto_vault.decrypt_secret(st.gemini_api_key_enc))
        if not key:
            return {"status": "SUCCESS", "models": default_models}
        test_client, _ = build_gemini_client(key)
        fetched_models = []
        for m in test_client.models.list():
            raw_name = m.name if hasattr(m, "name") else str(m)
            name = raw_name.strip().removeprefix("models/")
            disp = getattr(m, "display_name", name)
            if "gemini" in name.lower() and ("3" in name.lower() or "flash" in name.lower() or "pro" in name.lower()):
                fetched_models.append({"id": name, "display_name": f"{disp} ({name})"})

        if fetched_models:
            return {"status": "SUCCESS", "models": fetched_models}
    except Exception:
        pass

    return {"status": "SUCCESS", "models": default_models}


@router.post("/test-gemini")
def test_gemini_key(payload: Optional[TestGeminiKeySchema] = None, db: Session = Depends(get_db)):
    """
    Test Gemini API key validity and measure response latency via official google-genai SDK.
    Explicitly tests the user's selected/provided model using the v1beta endpoint.
    """
    st = db.query(AppSettings).filter_by(id=1).first()
    key_to_test = None

    if payload and payload.api_key and payload.api_key.strip():
        k = payload.api_key.strip()
        if not crypto_vault.is_masked_value(k) and k != "••••••••":
            key_to_test = sanitize_gemini_api_key(k)

    if not key_to_test and st and st.gemini_api_key_enc:
        key_to_test = sanitize_gemini_api_key(crypto_vault.decrypt_secret(st.gemini_api_key_enc))

    if not key_to_test:
        raise HTTPException(
            status_code=400,
            detail={"error": "NO_API_KEY", "message": "No Gemini API key provided or saved in database."},
        )

    raw_model = (payload.model if payload and payload.model else None) or (st.gemini_live_model if st else "gemini-3.8-flash")
    target_model = raw_model.strip().removeprefix("models/")
    if "2.5" in target_model or "2.0" in target_model:
        target_model = "gemini-3.8-flash"

    # Try Google AI Studio (v1beta) first (works for both AIza and Gemini Developer API AQ. keys);
    # automatically fall back to Vertex AI Express ONLY if an AQ. key returns API_KEY_INVALID on AI Studio.
    test_client, key_mode = build_gemini_client(key_to_test, prefer_vertex=False)

    try:
        t0 = time.perf_counter()
        try:
            resp = test_client.models.generate_content(
                model=target_model,
                contents="State 'CONNECTED' in one word.",
            )
        except Exception as first_err:
            if key_to_test.startswith("AQ.") and "API_KEY_INVALID" in str(first_err):
                test_client, key_mode = build_gemini_client(key_to_test, prefer_vertex=True)
                t0 = time.perf_counter()
                resp = test_client.models.generate_content(
                    model=target_model,
                    contents="State 'CONNECTED' in one word.",
                )
            else:
                raise
        latency_ms = int((time.perf_counter() - t0) * 1000)
        reply_text = resp.text.strip() if resp and resp.text else "CONNECTED"
        try:
            record_gemini_usage(
                db=db,
                model_id=target_model,
                call_purpose="KEY_TEST",
                response=resp,
                latency_ms=latency_ms,
                symbol="GLOBAL",
            )
        except Exception:
            pass
        return {
            "status": "SUCCESS",
            "ok": True,
            "message": f"Successfully verified Gemini API key ({key_mode}) on model '{target_model}' in {latency_ms}ms.",
            "model": target_model,
            "tested_model": target_model,
            "key_mode": key_mode,
            "latency_ms": latency_ms,
            "response_text": reply_text,
        }
    except Exception as e:
        err_msg = str(e)
        hint = ""
        if "API_KEY_INVALID" in err_msg:
            if key_mode == "VERTEX_AI_EXPRESS":
                hint = (
                    " (Detected Vertex AI Express 'AQ.' key; verify the key has not expired/been revoked in "
                    "Google Cloud Vertex AI, or generate a Google AI Studio 'AIzaSy...' key at aistudio.google.com/apikey.)"
                )
            else:
                hint = (
                    " (Verify the key starts with 'AIzaSy...' from aistudio.google.com/apikey and has no "
                    "IP/referrer restriction blocking this server.)"
                )
        raise HTTPException(
            status_code=400,
            detail={
                "error": "GEMINI_TEST_FAILED",
                "model": target_model,
                "key_mode": key_mode,
                "message": f"Gemini API verification failed on '{target_model}' [{key_mode}]: {err_msg}{hint}",
            },
        )


@router.get("/risk-governor/status")
def get_risk_governor_status(account_type: Optional[str] = None, db: Session = Depends(get_db)):
    """Return single-authority RiskGovernor live telemetry, baselines, limits, and active locks."""
    from backend.app.core.risk_governor import risk_governor
    return risk_governor.get_status(db, account_type=account_type)


@router.post("/risk-governor/ack-weekly")
def acknowledge_weekly_drawdown_lock(account_type: Optional[str] = None, db: Session = Depends(get_db)):
    """Explicit operator acknowledgement to clear the weekly drawdown lock."""
    from backend.app.core.risk_governor import risk_governor
    return risk_governor.acknowledge_weekly_lock(db, account_type=account_type)


@router.post("/risk-governor/ack-monthly")
def acknowledge_monthly_drawdown_review(account_type: Optional[str] = None, db: Session = Depends(get_db)):
    """Explicit operator review acknowledgement to clear the peak-to-trough drawdown lock."""
    from backend.app.core.risk_governor import risk_governor
    return risk_governor.acknowledge_monthly_review(db, account_type=account_type)
