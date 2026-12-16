"""Tests for strategy_research_log, DSL-hash dedupe, and Gemini per-pair summary."""

from backend.app.strategy_factory.research_memory import (
    build_pair_research_summary,
    is_dsl_hash_tested,
    log_research_result,
)


def test_strategy_research_log_dedupe_and_summary(db_session):
    row = log_research_result(
        db_session,
        pair="GOLD#",
        family="session_breakout_v1",
        tf="H1",
        dsl_hash="abc12345def67890",
        pf=1.45,
        expectancy=0.32,
        max_dd=8.5,
        trades=75,
        verdict="PASS",
        fail_reason=None,
    )
    assert row.id is not None
    assert is_dsl_hash_tested(db_session, "GOLD#", "H1", "abc12345def67890") is True
    assert is_dsl_hash_tested(db_session, "GOLD#", "M15", "abc12345def67890") is False
    assert is_dsl_hash_tested(db_session, "EURUSD#", "H1", "abc12345def67890") is False

    summary = build_pair_research_summary(db_session, "GOLD#", limit=20)
    assert "GOLD#" in summary
    assert "session_breakout_v1" in summary
    assert "abc12345" in summary
    assert "PASS" in summary
    assert len(summary) <= 600


def test_build_pair_research_summary_caps_at_600_chars(db_session):
    for i in range(25):
        log_research_result(
            db_session,
            pair="EURUSD#",
            family=f"long_strategy_family_name_{i}",
            tf="M15",
            dsl_hash=f"hash_{i:016d}",
            pf=1.05,
            expectancy=-0.02,
            max_dd=12.4,
            trades=42,
            verdict="FAIL",
            fail_reason="INSUFFICIENT_IS_TRADES_VERY_LONG_REASON_TEXT_HERE",
        )
    summary = build_pair_research_summary(db_session, "EURUSD#", limit=20, max_chars=600)
    assert len(summary) <= 600
    assert "EURUSD#" in summary

