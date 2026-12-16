"""Tests for per-TF IS/OOS min trade gates in FactoryValidationConfig."""

from backend.app.strategy_factory.factory import FactoryValidationConfig


def test_per_tf_min_trade_gates():
    cfg = FactoryValidationConfig()
    assert cfg.min_is_trades_for_tf("M1") == 150
    assert cfg.min_oos_trades_for_tf("M1") == 75
    assert cfg.min_is_trades_for_tf("M5") == 150
    assert cfg.min_oos_trades_for_tf("M5") == 75
    assert cfg.min_is_trades_for_tf("M15") == 80
    assert cfg.min_oos_trades_for_tf("M15") == 40
    assert cfg.min_is_trades_for_tf("H1") == 50
    assert cfg.min_oos_trades_for_tf("H1") == 25
    assert cfg.min_is_trades_for_tf("H4") == 30
    assert cfg.min_oos_trades_for_tf("H4") == 15
    # Unchanged statistical/risk gates
    assert cfg.min_deflated_sharpe == 0.95
    assert cfg.max_mc_dd95_r == 16.0
    assert cfg.stress_spread_mult == 1.5
    assert cfg.stress_slippage_mult == 2.0
    assert cfg.min_holdout_trades == 30
    assert cfg.holdout_min_pf == 1.10


def test_explicit_override_preserved():
    cfg = FactoryValidationConfig(min_is_trades=100, min_oos_trades_scalp=20, min_oos_trades_swing=10)
    assert cfg.min_is_trades_for_tf("M5") == 100
    assert cfg.min_oos_trades_for_tf("M15") == 20
    assert cfg.min_oos_trades_for_tf("H1") == 10
