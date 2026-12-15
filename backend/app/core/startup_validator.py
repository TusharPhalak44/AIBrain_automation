"""Phase 6.6 Startup Configuration & AUTO-Readiness Validator.

Refuses to enter AUTO execution mode if:
1. Broker timezone offset (broker_tz_offset_sec) is outside valid UTC range [-43200, 50400].
2. Any enabled TradingPairBot is missing valid contract specs (contract_size, tick_size, tick_value, volume_min).
3. Stop/target MTF engine settings (structure_tf, entry_tf, m15_tp2_atr_cap_mult) are missing or invalid.

When checks fail and enforce_downgrade=True, downgrades execution_mode from AUTO to MONITOR,
records a WARNING SystemHealthEvent, and returns the exact list of blocking warnings.
"""

import json
import logging
from typing import Any, Dict, List
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, SystemHealthEvent, TradingPairBot

logger = logging.getLogger(__name__)


def validate_startup_auto_readiness(
    db: Session,
    enforce_downgrade: bool = True,
) -> Dict[str, Any]:
    """Validate critical configuration before allowing AUTO execution mode."""
    warnings: List[str] = []
    st = db.query(AppSettings).filter_by(id=1).first()
    if not st:
        warnings.append("AppSettings singleton (id=1) is missing.")
        return {"auto_ready": False, "downgraded": False, "warnings": warnings}

    # 1. Broker time offset sanity check (UTC-12 to UTC+14)
    tz_off = int(getattr(st, "broker_tz_offset_sec", 7200) or 0)
    if tz_off < -43200 or tz_off > 50400:
        warnings.append(
            f"Invalid broker_tz_offset_sec={tz_off} (expected between -43200 and 50400)."
        )

    # 2. Stop/target MTF engine settings check
    struct_tf = (getattr(st, "structure_tf", "") or "").upper()
    entry_tf = (getattr(st, "entry_tf", "") or "").upper()
    cap_mult = float(getattr(st, "m15_tp2_atr_cap_mult", 0.0) or 0.0)
    if struct_tf not in ("M5", "M15", "M30", "H1"):
        warnings.append(f"Invalid stop/target structure_tf='{struct_tf}'.")
    if entry_tf not in ("M1", "M5", "M15"):
        warnings.append(f"Invalid entry_tf='{entry_tf}'.")
    if cap_mult <= 0 or cap_mult > 20.0:
        warnings.append(f"Invalid m15_tp2_atr_cap_mult={cap_mult} (expected 0 < mult <= 20).")

    # 3. Enabled symbol spec sync check
    enabled_pairs = db.query(TradingPairBot).filter_by(enabled=True).all()
    if not enabled_pairs:
        warnings.append("No enabled TradingPairBot symbols configured.")
    else:
        for p in enabled_pairs:
            if (
                float(p.contract_size or 0) <= 0
                or float(p.tick_size or 0) <= 0
                or float(p.tick_value or 0) <= 0
                or float(p.volume_min or 0) <= 0
            ):
                warnings.append(
                    f"Enabled pair '{p.symbol}' has unsynced/zero contract specs "
                    f"(contract={p.contract_size}, tick_size={p.tick_size}, tick_value={p.tick_value}, vol_min={p.volume_min})."
                )

    auto_ready = len(warnings) == 0
    downgraded = False

    if (not auto_ready) and enforce_downgrade and st.execution_mode == "AUTO":
        st.execution_mode = "MONITOR"
        downgraded = True
        db.add(
            SystemHealthEvent(
                event_time_utc=now_utc(),
                account_type=st.active_account_type,
                component="STARTUP_VALIDATOR",
                severity="WARNING",
                title="AUTO Mode Refused on Startup (Downgraded to MONITOR)",
                details_json=json.dumps({"warnings": warnings}),
            )
        )
        db.commit()
        logger.warning(f"Startup validator refused AUTO mode -> downgraded to MONITOR: {warnings}")

    return {
        "auto_ready": auto_ready,
        "downgraded": downgraded,
        "execution_mode": st.execution_mode,
        "warnings": warnings,
    }
