"""A research failure says why signals never became trades (e.g. spread too large a share of the stop)."""
from backend.app.strategy_factory.strategy_generator import _normalize_fail_reason
from backend.app.strategy_factory.worker import dominant_plan_reject, plan_reject_category


def test_refused_plans_are_grouped_into_stable_categories():
    assert plan_reject_category("Spread friction excessive: spread is 85.2% of SL (max 25.0% for AUDUSD# SCALP)") == "SPREAD_FRICTION"
    assert plan_reject_category("Net R:R ratio 1.11 < minimum required 1.15 TP1 for SCALP (after spread 0.00023)") == "NET_RR_BELOW_MIN"
    assert plan_reject_category("") == "INVALID_PLAN"


def test_failure_names_the_dominant_reason_only_when_it_explains_most_signals():
    out = {"plan_signals": 1842, "plan_rejects": {"SPREAD_FRICTION": 1837, "NET_RR_BELOW_MIN": 3}}
    msg = dominant_plan_reject(out)
    assert msg.startswith("SIGNALS_DROPPED_SPREAD_FRICTION (1837 of 1842")
    assert _normalize_fail_reason(msg) == "SIGNALS_DROPPED_SPREAD_FRICTION"
    assert dominant_plan_reject({"plan_signals": 100, "plan_rejects": {"SPREAD_FRICTION": 20}}) is None
    assert dominant_plan_reject({"plan_signals": 0, "plan_rejects": {}}) is None
