"""Health and System Status API Routes."""

from fastapi import APIRouter, Depends, Request
import secrets
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.app.core.auth import ensure_api_auth_token, require_api_auth
from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.core.watchdog import watchdog
from backend.app.db.session import get_db
from backend.app.mt5_bridge.connector import mt5_connector

router = APIRouter(prefix="/health", tags=["System Health"])


def _is_authenticated_request(request: Request) -> bool:
    auth_hdr = request.headers.get("authorization") or ""
    if not auth_hdr.lower().startswith("bearer "):
        return False
    token = auth_hdr[7:].strip()
    expected = ensure_api_auth_token()
    return bool(token and expected and secrets.compare_digest(token, expected))


@router.get("")
async def get_health(request: Request, db: Session = Depends(get_db)):
    """
    Phase 4.4 Health Endpoint:
    - Unauthenticated callers receive ONLY minimal status, UTC/IST timestamps, and component booleans.
    - Authenticated Bearer callers receive full diagnostics (`gemini_calls`, `startup_validation`, detailed components).
    """
    db_ok = False
    try:
        res = db.execute(text("SELECT 1")).scalar()
        db_ok = (res == 1)
    except Exception:
        db_ok = False

    now = now_utc()
    status_val = "HEALTHY" if (db_ok and watchdog.db_healthy) else "DEGRADED"

    if not _is_authenticated_request(request):
        return {
            "status": status_val,
            "current_time_utc": now.isoformat(),
            "current_time_ist": to_ist_str(now),
            "components": {
                "mysql": db_ok and watchdog.db_healthy,
                "mt5_bridge": bool(mt5_connector.is_connected) and watchdog.broker_link_ok,
                "watchdog": bool(watchdog._running),
            },
        }

    from backend.app.ai_brain.scheduler import scheduler
    from backend.app.ai_brain.usage_tracker import get_daily_llm_usage
    from backend.app.core.logging_config import get_error_count_last_1h
    from backend.app.core.startup_validator import validate_startup_auto_readiness

    startup_check = validate_startup_auto_readiness(db, enforce_downgrade=False) if db_ok else {"auto_ready": False, "warnings": ["DB disconnected"]}
    daily_llm = get_daily_llm_usage(db=db) if db_ok else {}

    return {
        "status": status_val,
        "current_time_utc": now.isoformat(),
        "current_time_ist": to_ist_str(now),
        "errors_last_1h": get_error_count_last_1h(),
        "gemini_calls": scheduler.get_gemini_call_counters(),
        "daily_tokens_by_model": daily_llm.get("by_model", {}),
        "daily_token_usage": {
            "date_utc": daily_llm.get("date_utc"),
            "total_tokens": daily_llm.get("total_tokens", 0),
            "radar_tokens_today": daily_llm.get("radar_tokens_today", 0),
            "radar_daily_token_budget": daily_llm.get("radar_daily_token_budget", 1500000),
            "screen_model": daily_llm.get("screen_model"),
            "screen_tokens_today": daily_llm.get("screen_tokens_today", 0),
            "screen_daily_token_budget": daily_llm.get("screen_daily_token_budget", 500000),
            "decision_model": daily_llm.get("decision_model"),
            "decision_tokens_today": daily_llm.get("decision_tokens_today", 0),
            "decision_daily_token_budget": daily_llm.get("decision_daily_token_budget", 1000000),
        },
        "startup_validation": startup_check,
        "components": {
            "mysql": {
                "status": "CONNECTED" if db_ok else "DISCONNECTED",
                "watchdog_db_healthy": watchdog.db_healthy,
                "offline_spool_records": len(watchdog.get_spooled_records()),
            },
            "mt5_bridge": {
                "is_connected": bool(mt5_connector.is_connected) and watchdog.broker_link_ok,
                "broker_lost_since_utc": watchdog.broker_lost_since_utc.isoformat() if watchdog.broker_lost_since_utc else None,
                "active_profile": mt5_connector.connected_account_type,
            },
            "watchdog": {
                "active": watchdog._running,
            },
        },
    }


@router.post("/smoke-check", dependencies=[Depends(require_api_auth)])
async def execute_smoke_check(db: Session = Depends(get_db)):
    """1-Click Comprehensive System Smoke Check across all operational bridges."""
    import time
    from backend.app.db.models import AppSettings, MT5AccountProfile, StrategyScript

    t0 = time.perf_counter()
    results = {}
    st = None

    # 1. MySQL Health
    try:
        res = db.execute(text("SELECT 1")).scalar()
        st = db.query(AppSettings).filter_by(id=1).first()
        strat_cnt = db.query(StrategyScript).count()
        results["mysql"] = {
            "status": "PASS",
            "message": f"Connected to MySQL xm_trading_v2. {strat_cnt} strategies available.",
        }
    except Exception as e:
        results["mysql"] = {"status": "FAIL", "message": str(e)}

    # 2. MT5 IPC Bridge
    results["mt5_bridge"] = {
        "status": "FAIL" if not watchdog.broker_link_ok else ("PASS" if mt5_connector.is_connected else "STANDBY"),
        "message": (
            "MetaTrader is open but has no connection to the broker"
            if not watchdog.broker_link_ok
            else (f"Connected ({mt5_connector.connected_account_type})" if mt5_connector.is_connected else "Terminal disconnected")
        ),
        "is_connected": bool(mt5_connector.is_connected) and watchdog.broker_link_ok,
    }

    # 3. Watchdog & Spool
    results["watchdog"] = {
        "status": "PASS",
        "spool_count": len(watchdog.get_spooled_records()),
        "db_healthy": watchdog.db_healthy,
    }

    # 4. Gemini AI Configuration
    try:
        from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
        has_key = bool(st and st.gemini_api_key_enc)
        results["gemini_ai"] = {
            "status": "PASS" if has_key else "STANDBY",
            "message": f"Configured ({st.gemini_live_model})" if has_key else "No API key configured in vault",
            "has_key": has_key,
        }
    except Exception as e:
        results["gemini_ai"] = {"status": "FAIL", "message": str(e)}

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    all_pass = all(v["status"] in ("PASS", "STANDBY") for v in results.values())

    return {
        "status": "HEALTHY" if all_pass else "DEGRADED",
        "elapsed_ms": elapsed_ms,
        "results": results,
        "timestamp_ist": to_ist_str(now_utc()),
    }

