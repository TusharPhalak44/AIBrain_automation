"""Tests for zero-LLM near-miss local parameter sweep."""

from backend.app.strategy_factory.factory import (
    generate_near_miss_sweep_specs,
    is_near_miss_candidate,
)
from backend.app.strategy_factory.search_space import CombinationSpec


def test_is_near_miss_candidate_triggers():
    # IS exp > 0 but trades < min_is_trades
    assert is_near_miss_candidate({"trades": 40, "expectancy_r": 0.15, "profit_factor": 1.4}, min_is_trades=80) is True
    # PF in [0.9, 1.3] even with enough trades or negative exp
    assert is_near_miss_candidate({"trades": 90, "expectancy_r": -0.01, "profit_factor": 0.95}, min_is_trades=80) is True
    assert is_near_miss_candidate({"trades": 90, "expectancy_r": 0.05, "profit_factor": 1.25}, min_is_trades=80) is True
    # Zero trades or clear loser (PF < 0.9, exp <= 0) -> NOT near-miss
    assert is_near_miss_candidate({"trades": 0, "expectancy_r": 0.0, "profit_factor": 0.0}, min_is_trades=80) is False
    assert is_near_miss_candidate({"trades": 90, "expectancy_r": -0.25, "profit_factor": 0.65}, min_is_trades=80) is False


def test_generate_near_miss_sweep_specs_unique_and_bounded():
    base = CombinationSpec(
        strategy_id="session_breakout_v1",
        strategy_params={"atr_mult": 1.5},
        symbol="GOLD#",
        signal_tf="M15",
        trigger_tf="M15",
        htf_filter="H1",
        session_window="LONDON",
    )
    variants = generate_near_miss_sweep_specs(
        base,
        {"atr_mult": {"type": "float", "min": 1.0, "max": 2.5, "step": 0.5, "default": 1.5}},
        max_variants=4,
    )
    assert 1 <= len(variants) <= 4
    hashes = {v.combo_hash for v in variants}
    assert base.combo_hash not in hashes
    assert len(hashes) == len(variants)
    assert any(v.session_window == "ALL" for v in variants)
