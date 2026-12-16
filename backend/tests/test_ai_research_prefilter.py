"""Tests for AI Strategy Lab pre-filter: full-cell DONT ban skip, hard prompt constraints, and local repair."""

import json
from types import SimpleNamespace

from backend.app.strategy_factory.research_scheduler import _cell_is_fully_banned_by_dont_rules
from backend.app.strategy_factory.strategy_generator import (
    _repair_spec_locally_against_dont_rules,
    coerce_proposal_to_combination_spec,
    format_dont_rules_hard_constraints,
)


def _rule(rule_id=1, pair="GOLD#", setup="ema_pullback_v1", session="ALL", text="Non Profitable", matcher=None):
    return SimpleNamespace(
        id=rule_id,
        active=True,
        rule_type="DONT",
        scope_pair=pair,
        scope_setup=setup,
        scope_session=session,
        rule_text=text,
        matcher_json=json.dumps(matcher) if matcher is not None else None,
    )


def test_cell_is_fully_banned_respects_scope_block_all_matcher():
    r = _rule(
        pair="GOLD#",
        setup="ema_pullback_v1",
        session="ALL",
        matcher={
            "rule_type": "DONT",
            "scope_pair": "GOLD#",
            "scope_setup": "ema_pullback_v1",
            "scope_session": "ALL",
            "scope_block_all": True,
        },
    )
    assert _cell_is_fully_banned_by_dont_rules("GOLD#", "ema_pullback_v1", [r]) is True
    assert _cell_is_fully_banned_by_dont_rules("GOLD#", "session_breakout_v1", [r]) is False
    assert _cell_is_fully_banned_by_dont_rules("EURUSD#", "ema_pullback_v1", [r]) is False


def test_cell_not_fully_banned_when_session_scoped():
    r = _rule(
        pair="EURUSD#",
        setup="session_breakout_v1",
        session="LONDON",
        matcher={"rule_type": "DONT", "scope_pair": "EURUSD#", "scope_setup": "session_breakout_v1", "scope_session": "LONDON", "scope_block_all": True},
    )
    assert _cell_is_fully_banned_by_dont_rules("EURUSD#", "session_breakout_v1", [r]) is False


def test_format_dont_rules_and_local_session_repair():
    r = _rule(
        rule_id=6,
        pair="EURUSD#",
        setup="session_breakout_v1",
        session="LONDON",
        text="Non Profitable",
        matcher={"rule_type": "DONT", "scope_pair": "EURUSD#", "scope_setup": "session_breakout_v1", "scope_session": "LONDON", "scope_block_all": True},
    )
    txt = format_dont_rules_hard_constraints([r], target_symbol="EURUSD#", target_setup="session_breakout_v1")
    assert "DO NOT USE" in txt
    assert "EURUSD" in txt
    assert "LONDON" in txt

    spec, _, _ = coerce_proposal_to_combination_spec(
        {"symbol": "EURUSD#", "strategy_id": "session_breakout_v1", "signal_tf": "M15", "session_window": "LONDON"},
        fallback_symbol="EURUSD#",
        fallback_setup="session_breakout_v1",
        fallback_tf="M15",
    )
    repaired, blocked, reason = _repair_spec_locally_against_dont_rules(spec, [r])
    assert blocked is False
    assert reason is None
    assert repaired.session_window != "LONDON"
