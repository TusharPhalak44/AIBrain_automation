"""Tests for Strategy Wallet: PASS -> auto-DEMO min lot, LIVE stays manual, 20-trade negative-exp auto-retire."""

from decimal import Decimal

from backend.app.db.models import Combination, StrategyWallet, TradeLedger
from backend.app.strategy_factory.strategy_wallet import (
    add_passing_strategy_to_wallet,
    evaluate_wallet_demo_retirement,
)


def _make_combo(combo_hash: str, strategy_id: str, tf: str) -> Combination:
    return Combination(
        combo_hash=combo_hash,
        strategy_id=strategy_id,
        params_json="{}",
        symbol="GOLD#",
        signal_tf=tf,
        trigger_tf=tf,
        htf_filter="H1",
        session_window="LONDON",
        days_json="[0,1,2,3,4]",
        news_filter_json="{}",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json="{}",
        regime_filter_json="{}",
    )


def test_pass_adds_to_wallet_demo_min_lot_live_manual(db_session):
    combo = _make_combo("wallet_test_hash_001", "session_breakout_v1", "M15")
    db_session.add(combo)
    db_session.commit()
    db_session.refresh(combo)

    w = add_passing_strategy_to_wallet(
        db_session,
        combination_id=combo.id,
        proposal_id=None,
        symbol="GOLD#",
        timeframe="M15",
        strategy_id="session_breakout_v1",
        dsl_hash="wallet_test_hash_001",
        name="GOLD# M15 Breakout",
        spec_json="{}",
        pf=1.65,
        expectancy_r=0.28,
        max_dd_pct=6.5,
        trades=95,
    )
    assert w.status == "DEMO_ACTIVE"
    assert w.demo_enabled is True
    assert w.min_lot_only is True
    assert w.live_enabled is False


def test_auto_retire_after_20_demo_trades_negative_expectancy(db_session):
    combo = _make_combo("wallet_retire_hash_002", "ema_pullback_v1", "H1")
    db_session.add(combo)
    db_session.commit()
    db_session.refresh(combo)

    w = add_passing_strategy_to_wallet(
        db_session,
        combination_id=combo.id,
        proposal_id=None,
        symbol="GOLD#",
        timeframe="H1",
        strategy_id="ema_pullback_v1",
        dsl_hash="wallet_retire_hash_002",
        name="GOLD# H1 Pullback",
        spec_json="{}",
        pf=1.40,
        expectancy_r=0.18,
        max_dd_pct=9.0,
        trades=60,
    )

    # Insert 20 closed DEMO trades with negative average expectancy (-0.15R)
    for i in range(20):
        db_session.add(
            TradeLedger(
                account_type="DEMO",
                position_id=900000 + i,
                symbol="GOLD#",
                direction="BUY",
                mode="SWING",
                magic_number=2001,
                lots=Decimal("0.01"),
                entry_price=Decimal("2600.00"),
                sl=Decimal("2590.00"),
                tp1=Decimal("2615.00"),
                tp2=Decimal("2625.00"),
                status="CLOSED",
                r_multiple=Decimal("-0.1500"),
                combination_id=combo.id,
            )
        )
    db_session.commit()

    res = evaluate_wallet_demo_retirement(db_session, min_demo_trades=20)
    assert res["retired_count"] == 1
    db_session.refresh(w)
    assert w.status == "RETIRED"
    assert w.demo_enabled is False
    assert w.live_enabled is False
    assert w.demo_trades == 20
    assert "AUTO_RETIRED" in (w.retire_reason or "")
