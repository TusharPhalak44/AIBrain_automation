"""Blocks by the spread/session gates never count as a learned rule over-filtering (false nightly alerts)."""
import json
from datetime import timedelta

from backend.app.ai_brain.learning.feature_store import record_trade_feature
from backend.app.ai_brain.learning.lifecycle_manager import run_lifecycle_transitions
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import LearnedPairRule, TradeFeature


def test_gate_blocks_and_backtest_rows_do_not_demote_a_live_rule(db_session):
    now = now_utc()
    db_session.query(TradeFeature).filter(TradeFeature.symbol == "USDCAD#").delete()
    rule = LearnedPairRule(
        rule_code="TEST_OF_KEEP_LIVE", symbol="USDCAD#", mode="SCALP", status="LIVE",
        condition_json=json.dumps({"field": "adr_used_pct", "op": ">", "value": 95.0}),
        action_json=json.dumps({"decision": "WAIT"}), created_at_utc=now - timedelta(days=3),
    )
    db_session.add(rule)
    for i in range(30):
        blocked = i < 27
        record_trade_feature(
            db_session, symbol="USDCAD#", mode="SCALP", direction="BUY",
            source="BLOCKED" if blocked else "PAPER", status="BLOCKED" if blocked else "TAKEN",
            entry_price=1.36 + i * 0.0001, sl=1.355, tp1=1.367, tp2=1.372,
            entry_time_utc=now - timedelta(hours=40 - i), blocked_by_gate="SPREAD_FILTER" if blocked else None,
            dedup_key=f"of_gate_{i}", commit=False,
        )
    db_session.commit()
    try:
        res = run_lifecycle_transitions(db_session, min_shadow_occurrences=20, max_block_rate_pct=60.0, seed=7)
        db_session.refresh(rule)
        assert rule.status == "LIVE"
        assert not any(a["symbol"] == "USDCAD#" for a in res["over_filtering_alerts"])
    finally:
        db_session.query(TradeFeature).filter(TradeFeature.symbol == "USDCAD#").delete()
        db_session.delete(rule)
        db_session.commit()
