"""Versioned Pre-Entry Feature Store (`trade_features`) & Leakage Guard (AIBrain V4 Phase 3.1).

Strictly separates pre-entry features (all knowable BEFORE entry) from post-entry / outcome
columns (`realized_r`, `realized_pnl_usd`, `exit_reason`, `would_have_r`,
`would_have_exit_reason`, `counterfactual_resolved_at_utc`).
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import io
import json
import logging
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.core.instruments import infer_session_tag
from backend.app.db.models import TradeFeature

logger = logging.getLogger(__name__)

FEATURE_SCHEMA_VERSION = 1

# Strictly pre-entry fields (knowable BEFORE order dispatch)
PRE_ENTRY_FEATURE_FIELDS = frozenset({
    "symbol",
    "mode",
    "direction",
    "session",
    "entry_hour_utc",
    "weekday",
    "htf_consensus",
    "htf_per_tf",
    "htf_bias_conflict",
    "regime",
    "m15_atr_14",
    "atr_percentile",
    "spread_pct_of_sl",
    "sl_atr_mult",
    "m15_swing_distance_r",
    "planned_rr",
    "adr_used_pct",
    "dealing_range_pct",
    "minutes_to_news",
    "trigger_type",
    "m1_candle_stats",
    "correlation_open_count",
    "consecutive_losses",
    "entry_price",
    "sl",
    "tp1",
    "tp2",
})

# Strictly forbidden post-entry / outcome columns for rule proposal & pre-entry leakage checks
OUTCOME_FORBIDDEN_FIELDS = frozenset({
    "realized_r",
    "realized_pnl_usd",
    "exit_reason",
    "would_have_r",
    "would_have_exit_reason",
    "counterfactual_resolved_at_utc",
    "net_pnl",
    "gross_pnl",
    "r_multiple",
    "exit_price",
    "closed_at_utc",
    "mae_r",
    "mfe_r",
    "peak_unrealized_r",
    "peak_unrealized_usd",
    "tp1_hit_after_sl",
    "outcome",
    "pnl",
})


def assert_no_feature_leakage(payload: Any, context_label: str = "rule_proposal") -> None:
    """
    Recursively inspect a dict/list payload and raise ValueError if ANY post-entry or
    outcome column is present. Protects rule proposal & pre-entry advisor prompts from leakage.
    """
    if isinstance(payload, dict):
        for k, v in payload.items():
            if str(k).strip().lower() in OUTCOME_FORBIDDEN_FIELDS:
                raise ValueError(
                    f"POST_ENTRY_LEAKAGE_DETECTED in {context_label}: forbidden outcome field '{k}' found."
                )
            assert_no_feature_leakage(v, context_label=context_label)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            assert_no_feature_leakage(item, context_label=context_label)


def extract_pre_entry_features_dict(row: TradeFeature) -> Dict[str, Any]:
    """Return ONLY pre-entry features from a TradeFeature row (zero outcome columns)."""
    def _parse(val: Optional[str], default: Any) -> Any:
        if not val:
            return default
        try:
            return json.loads(val)
        except Exception:
            return default

    return {
        "symbol": row.symbol,
        "mode": row.mode,
        "direction": row.direction,
        "session": row.session,
        "entry_hour_utc": int(row.entry_hour_utc or 0),
        "weekday": int(row.weekday or 0),
        "htf_consensus": row.htf_consensus,
        "htf_per_tf": _parse(row.htf_per_tf_json, {}),
        "htf_bias_conflict": bool(row.htf_bias_conflict),
        "regime": row.regime,
        "m15_atr_14": float(row.m15_atr_14 or 0.0),
        "atr_percentile": float(row.atr_percentile or 50.0),
        "spread_pct_of_sl": float(row.spread_pct_of_sl or 0.0),
        "sl_atr_mult": float(row.sl_atr_mult or 0.0),
        "m15_swing_distance_r": float(row.m15_swing_distance_r or 0.0),
        "planned_rr": float(row.planned_rr or 0.0),
        "adr_used_pct": float(row.adr_used_pct or 0.0),
        "dealing_range_pct": float(row.dealing_range_pct or 50.0),
        "minutes_to_news": int(row.minutes_to_news if row.minutes_to_news is not None else 9999),
        "trigger_type": row.trigger_type,
        "m1_candle_stats": _parse(row.m1_candle_stats_json, {}),
        "correlation_open_count": int(row.correlation_open_count or 0),
        "consecutive_losses": int(row.consecutive_losses or 0),
        "entry_price": float(row.entry_price or 0.0),
        "sl": float(row.sl or 0.0),
        "tp1": float(row.tp1 or 0.0),
        "tp2": float(row.tp2 or 0.0),
    }


def _compute_dedup_key(
    source: str,
    symbol: str,
    mode: str,
    direction: str,
    entry_time_utc: datetime,
    entry_price: float,
    trade_ledger_id: Optional[int] = None,
) -> str:
    if trade_ledger_id is not None:
        return f"ledger:{trade_ledger_id}"
    ts_bucket = entry_time_utc.strftime("%Y-%m-%dT%H:%M")
    raw = f"{source.upper()}|{symbol.rstrip('#').upper()}|{mode.upper()}|{direction.upper()}|{ts_bucket}|{round(entry_price, 4)}"
    return f"tf_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}"


def record_trade_feature(
    db: Session,
    *,
    symbol: str,
    mode: str,
    direction: str,
    source: str = "LIVE",
    status: str = "TAKEN",
    entry_price: float = 0.0,
    sl: float = 0.0,
    tp1: float = 0.0,
    tp2: float = 0.0,
    entry_time_utc: Optional[datetime] = None,
    trade_ledger_id: Optional[int] = None,
    backtest_run_id: Optional[int] = None,
    strategy_ids: Optional[List[int]] = None,
    signal_source: Optional[str] = None,
    blocked_by_gate: Optional[str] = None,
    blocked_by_rule_code: Optional[str] = None,
    shadow_rule_hits: Optional[List[str]] = None,
    arbiter_decision: Optional[Dict[str, Any]] = None,
    gate_result: Optional[Dict[str, Any]] = None,
    features: Optional[Dict[str, Any]] = None,
    realized_r: Optional[float] = None,
    realized_pnl_usd: Optional[float] = None,
    exit_reason: Optional[str] = None,
    dedup_key: Optional[str] = None,
    commit: bool = True,
) -> TradeFeature:
    """
    Persist a versioned `TradeFeature` row idempotently (de-duplicated by `dedup_key`).
    Used for LIVE, PAPER, BACKTEST, and BLOCKED/skipped setups.
    """
    ts = entry_time_utc or now_utc()
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)

    dkey = dedup_key or _compute_dedup_key(
        source=source,
        symbol=symbol,
        mode=mode,
        direction=direction,
        entry_time_utc=ts,
        entry_price=entry_price,
        trade_ledger_id=trade_ledger_id,
    )
    existing = db.query(TradeFeature).filter_by(dedup_key=dkey).first()
    if existing is not None:
        if realized_r is not None and existing.realized_r is None:
            existing.realized_r = Decimal(str(round(float(realized_r), 4)))
        if realized_pnl_usd is not None and existing.realized_pnl_usd is None:
            existing.realized_pnl_usd = Decimal(str(round(float(realized_pnl_usd), 2)))
        if exit_reason and not existing.exit_reason:
            existing.exit_reason = str(exit_reason)[:48]
        if commit:
            db.commit()
        return existing

    f = features or {}
    sl_dist = abs(entry_price - sl) if (entry_price > 0 and sl > 0) else 0.0
    tp_dist = abs((tp2 or tp1) - entry_price) if (entry_price > 0 and (tp2 or tp1) > 0) else 0.0
    m15_atr = float(f.get("m15_atr_14", 0.0) or 0.0)
    planned_rr_val = float(f.get("planned_rr") or (tp_dist / sl_dist if sl_dist > 1e-9 else 0.0))
    sl_atr_mult_val = float(f.get("sl_atr_mult") or (sl_dist / m15_atr if m15_atr > 1e-9 else 0.0))
    htf_cons = str(f.get("htf_consensus", "NEUTRAL") or "NEUTRAL").upper()
    htf_conflict = bool(
        f.get(
            "htf_bias_conflict",
            (direction.upper() == "BUY" and htf_cons == "BEARISH")
            or (direction.upper() == "SELL" and htf_cons == "BULLISH"),
        )
    )

    row = TradeFeature(
        schema_version=FEATURE_SCHEMA_VERSION,
        dedup_key=dkey,
        source=source.upper(),
        status=status.upper(),
        trade_ledger_id=trade_ledger_id,
        backtest_run_id=backtest_run_id,
        symbol=symbol,
        mode=mode.upper(),
        direction=direction.upper(),
        strategy_ids_json=json.dumps(strategy_ids or []),
        signal_source=signal_source,
        blocked_by_gate=blocked_by_gate,
        blocked_by_rule_code=blocked_by_rule_code,
        shadow_rule_hits_json=json.dumps(shadow_rule_hits or []),
        arbiter_decision_json=json.dumps(arbiter_decision, default=str) if arbiter_decision else None,
        gate_result_json=json.dumps(gate_result, default=str) if gate_result else None,
        entry_time_utc=ts,
        session=str(f.get("session") or infer_session_tag(ts)),
        entry_hour_utc=int(f.get("entry_hour_utc", ts.hour)),
        weekday=int(f.get("weekday", ts.weekday())),
        htf_consensus=htf_cons,
        htf_per_tf_json=json.dumps(f.get("htf_per_tf") or {}),
        htf_bias_conflict=htf_conflict,
        regime=str(f.get("regime") or "UNKNOWN").upper()[:32],
        m15_atr_14=Decimal(str(round(m15_atr, 6))),
        atr_percentile=Decimal(str(round(float(f.get("atr_percentile", 50.0) or 50.0), 2))),
        spread_pct_of_sl=Decimal(str(round(float(f.get("spread_pct_of_sl", 0.0) or 0.0), 4))),
        sl_atr_mult=Decimal(str(round(sl_atr_mult_val, 4))),
        m15_swing_distance_r=Decimal(str(round(float(f.get("m15_swing_distance_r", 0.0) or 0.0), 4))),
        planned_rr=Decimal(str(round(planned_rr_val, 4))),
        adr_used_pct=Decimal(str(round(float(f.get("adr_used_pct", 0.0) or 0.0), 2))),
        dealing_range_pct=Decimal(str(round(float(f.get("dealing_range_pct", 50.0) or 50.0), 2))),
        minutes_to_news=int(f.get("minutes_to_news", 9999) if f.get("minutes_to_news") is not None else 9999),
        trigger_type=str(f.get("trigger_type") or "")[:48] or None,
        m1_candle_stats_json=json.dumps(f.get("m1_candle_stats") or {}),
        correlation_open_count=int(f.get("correlation_open_count", 0) or 0),
        consecutive_losses=int(f.get("consecutive_losses", 0) or 0),
        entry_price=Decimal(str(round(float(entry_price), 6))),
        sl=Decimal(str(round(float(sl), 6))),
        tp1=Decimal(str(round(float(tp1), 6))),
        tp2=Decimal(str(round(float(tp2), 6))),
        realized_r=Decimal(str(round(float(realized_r), 4))) if realized_r is not None else None,
        realized_pnl_usd=Decimal(str(round(float(realized_pnl_usd), 2))) if realized_pnl_usd is not None else None,
        exit_reason=str(exit_reason)[:48] if exit_reason else None,
        created_at_utc=now_utc(),
    )
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row


def update_feature_outcome(
    db: Session,
    trade_ledger_id: int,
    realized_r: Optional[float],
    realized_pnl_usd: Optional[float],
    exit_reason: Optional[str],
    commit: bool = True,
) -> Optional[TradeFeature]:
    """Attach realized outcome to an existing taken TradeFeature row after trade closure."""
    row = db.query(TradeFeature).filter_by(trade_ledger_id=trade_ledger_id).first()
    if not row:
        return None
    if realized_r is not None:
        row.realized_r = Decimal(str(round(float(realized_r), 4)))
    if realized_pnl_usd is not None:
        row.realized_pnl_usd = Decimal(str(round(float(realized_pnl_usd), 2)))
    if exit_reason:
        row.exit_reason = str(exit_reason)[:48]
    if commit:
        db.commit()
    return row


def export_features_csv(
    db: Session,
    symbol: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 5000,
) -> str:
    """Export feature store rows as CSV for external audit or statistical inspection."""
    q = db.query(TradeFeature)
    if symbol:
        clean = symbol.rstrip("#")
        q = q.filter((TradeFeature.symbol == symbol) | (TradeFeature.symbol == f"{clean}#"))
    if status:
        q = q.filter(TradeFeature.status == status.upper())
    rows = q.order_by(TradeFeature.entry_time_utc.desc()).limit(limit).all()

    buf = io.StringIO()
    cols = [
        "id", "schema_version", "source", "status", "trade_ledger_id", "symbol", "mode",
        "direction", "signal_source", "blocked_by_gate", "blocked_by_rule_code",
        "entry_time_utc", "session", "entry_hour_utc", "weekday", "htf_consensus",
        "htf_bias_conflict", "regime", "m15_atr_14", "atr_percentile", "spread_pct_of_sl",
        "sl_atr_mult", "m15_swing_distance_r", "planned_rr", "adr_used_pct",
        "dealing_range_pct", "minutes_to_news", "trigger_type", "correlation_open_count",
        "consecutive_losses", "entry_price", "sl", "tp1", "tp2",
        "realized_r", "realized_pnl_usd", "exit_reason", "would_have_r", "would_have_exit_reason",
    ]
    writer = csv.writer(buf)
    writer.writerow(cols)
    for r in rows:
        writer.writerow([getattr(r, c, "") for c in cols])
    return buf.getvalue()


def record_from_computed_features(
    db: Session,
    computed: Dict[str, Any],
    *,
    mode: str,
    direction: str,
    source: str,
    status: str,
    entry_price: float,
    sl: float,
    tp1: float,
    tp2: float,
    trade_ledger_id: Optional[int] = None,
    signal_source: Optional[str] = None,
    blocked_by_gate: Optional[str] = None,
    blocked_by_rule_code: Optional[str] = None,
    commit: bool = True,
) -> TradeFeature:
    """Persist a TradeFeature row directly from the shared `compute_features()` dictionary (leakage-guarded)."""
    assert_no_feature_leakage(computed, context_label="record_from_computed_features")
    import pandas as pd

    as_of_raw = computed.get("as_of_utc")
    entry_dt = pd.to_datetime(as_of_raw, utc=True).to_pydatetime() if as_of_raw else now_utc()
    htf_cons = str(computed.get("htf_bias_consensus", "NEUTRAL")).upper()
    dir_u = direction.upper()
    htf_conflict = (
        (dir_u == "BUY" and htf_cons == "BEARISH")
        or (dir_u == "SELL" and htf_cons == "BULLISH")
    )
    mapped = {
        "session": computed.get("session_tag"),
        "htf_consensus": htf_cons,
        "htf_per_tf": computed.get("htf_per_tf", {}),
        "htf_bias_conflict": htf_conflict,
        "regime": computed.get("market_regime", "UNKNOWN"),
        "m15_atr_14": computed.get("m15_atr_14", 0.0),
        "atr_percentile": computed.get("volatility_percentile_100"),
        "spread_pct_of_sl": computed.get("spread_pct_of_sl", 0.0),
        "adr_used_pct": computed.get("adr_used_pct", 0.0),
        "dealing_range_pct": computed.get("dealing_range_pct", 50.0),
        "minutes_to_news": computed.get("minutes_to_news", 999.0),
    }
    return record_trade_feature(
        db=db,
        symbol=str(computed.get("symbol", "GOLD#")),
        mode=mode,
        direction=dir_u,
        source=source,
        status=status,
        entry_price=entry_price,
        sl=sl,
        tp1=tp1,
        tp2=tp2,
        entry_time_utc=entry_dt,
        trade_ledger_id=trade_ledger_id,
        signal_source=signal_source,
        blocked_by_gate=blocked_by_gate,
        blocked_by_rule_code=blocked_by_rule_code,
        features=mapped,
        commit=commit,
    )
