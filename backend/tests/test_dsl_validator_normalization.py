"""DSL validator normalization: per-kind param allowlists, unknown-key rejection, single session source,
id-stable logic hashing, and legacy stored-family loading."""

from __future__ import annotations

import copy
import json

from fastapi.testclient import TestClient

from backend.app.api.server import create_app
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AIInventedSetup
from backend.app.db.session import get_db
from backend.app.strategy_factory.setup_dsl import (
    SetupDSLSpec,
    compute_dsl_logic_hash,
    describe_dsl_plain_english,
    make_dsl_family_id,
    normalize_dsl_setup,
    validate_dsl_setup_and_ast,
)
from backend.app.strategy_factory.strategy_generator import hydrate_invented_setup_adapter

# Setup #10 (ai_dsl_33daae7991) verbatim from GET /api/ai-research/setups.
SETUP_10_DSL = {
    "name": "OIL_H1_Sweep_Reclaim_Session_Expansion",
    "symbol": "OILCASH#",
    "signal_tf": "H1",
    "htf_filter": "H4",
    "mode": "SWING",
    "entry_type": "MARKET",
    "session_window": "ALL",
    "entry_trigger": {
        "kind": "SWEEP_RECLAIM", "lookback": 18, "wick_ratio_min": 0.35, "close_confirm": True,
        "atr_zone_mult": 0.5, "bb_std": 2.0, "fast_ema": 9, "slow_ema": 21, "trend_ema": 50,
        "kc_mult": 1.5, "min_mother_atr_mult": 0.8, "rsi_period": 14, "oversold": 30.0, "overbought": 70.0,
    },
    "filters": [
        {
            "kind": "SESSION_FILTER", "allowed_sessions": ["LONDON", "NY", "LONDON_NY_OVERLAP"],
            "period": 14, "lookback": 20, "ema_period": 50, "min_adx": 18.0, "min_atr_pct": 20.0,
            "max_atr_pct": 95.0, "min_body_ratio": 0.35, "min_mult": 1.2, "buy_min_rsi": 40.0,
            "buy_max_rsi": 72.0, "sell_min_rsi": 28.0, "sell_max_rsi": 60.0,
        },
        {
            "kind": "BODY_STRENGTH", "min_body_ratio": 0.35, "allowed_sessions": ["LONDON", "NY"],
            "period": 14, "lookback": 20, "ema_period": 50, "min_adx": 18.0, "min_atr_pct": 20.0,
            "max_atr_pct": 95.0, "min_mult": 1.2, "buy_min_rsi": 40.0, "buy_max_rsi": 72.0,
            "sell_min_rsi": 28.0, "sell_max_rsi": 60.0,
        },
    ],
    "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.8, "sl_buffer_atr": 0.1, "swing_lookback": 10},
    "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.4, "tp2_r": 2.8, "partial_pct_at_tp1": 50},
    "exit_profile": {
        "trail_mode": "ATR_CHANDELIER", "be_trigger_r": 1.0, "be_offset_r": 0.1,
        "chandelier_atr_mult": 2.5, "time_stop_bars": 48, "weekend_triple_swap_exit": True,
    },
    "rationale": "Crude oil frequently stops out liquidity pools outside key session ranges.",
}

EXPECTED_SETUP_10_NORMALIZED_BLOCKS = {
    "entry_trigger": {"kind": "SWEEP_RECLAIM", "lookback": 18, "wick_ratio_min": 0.35},
    "filters": [
        {"kind": "SESSION_FILTER", "allowed_sessions": ["LONDON", "NY", "LONDON_NY_OVERLAP"]},
        {"kind": "BODY_STRENGTH", "min_body_ratio": 0.35},
    ],
    "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.8},
    "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.4, "tp2_r": 2.8, "partial_pct_at_tp1": 50},
    "exit_profile": {
        "trail_mode": "ATR_CHANDELIER", "be_trigger_r": 1.0, "be_offset_r": 0.1,
        "chandelier_atr_mult": 2.5, "time_stop_bars": 48, "weekend_triple_swap_exit": True,
    },
}


def _legacy_hash(raw: dict) -> str:
    """The pre-fix hash: full model validation of the raw dict, no normalization."""
    return compute_dsl_logic_hash(SetupDSLSpec.model_validate(raw))


def test_setup_10_per_kind_stripping_produces_exact_normalized_dsl():
    res = normalize_dsl_setup(copy.deepcopy(SETUP_10_DSL))
    assert res.ok, res.error
    for key, expected in EXPECTED_SETUP_10_NORMALIZED_BLOCKS.items():
        assert res.normalized[key] == expected, key
    # Non-block fields preserved verbatim
    for key in ("name", "symbol", "signal_tf", "htf_filter", "mode", "entry_type", "session_window", "rationale"):
        assert res.normalized[key] == SETUP_10_DSL[key]

    # Every dropped key is in the audit trail
    w = set(res.warnings)
    for k in ("close_confirm", "bb_std", "fast_ema", "slow_ema", "trend_ema", "kc_mult", "rsi_period", "oversold", "overbought"):
        assert f"STRIPPED_UNUSED_PARAM: entry_trigger(SWEEP_RECLAIM).{k}" in w
    assert "STRIPPED_UNUSED_PARAM: filters[1](BODY_STRENGTH).allowed_sessions" in w
    assert "STRIPPED_UNUSED_PARAM: filters[0](SESSION_FILTER).min_adx" in w
    assert "STRIPPED_UNUSED_PARAM: sl_profile(ATR_MULT).swing_lookback" in w
    assert "STRIPPED_UNUSED_PARAM: sl_profile(ATR_MULT).sl_buffer_atr" in w

    # Family id is unchanged by normalization (trial accounting / dedupe stay stable)
    assert res.logic_hash == _legacy_hash(SETUP_10_DSL)
    assert make_dsl_family_id(res.logic_hash) == make_dsl_family_id(_legacy_hash(SETUP_10_DSL))

    # Normalizing the normalized output is idempotent and warning-free
    again = normalize_dsl_setup(res.normalized)
    assert again.ok and again.normalized == res.normalized and again.warnings == []


def test_setup_10_plain_english_has_single_session_line():
    res = normalize_dsl_setup(copy.deepcopy(SETUP_10_DSL))
    plain = describe_dsl_plain_english(res.spec)
    assert "Sessions:" not in plain
    assert plain.count("Session=") == 1
    assert "Session=LONDON/NY/LONDON_NY_OVERLAP" in plain
    assert "Candle body ≥ 35% of range" in plain
    assert "ATR_CHANDELIER 2.5×ATR" in plain


def test_mode_dependent_profile_stripping():
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["sl_profile"] = {"sl_mode": "SWING_STRUCTURE", "atr_period": 14, "atr_mult": 2.0, "sl_buffer_atr": 0.3, "swing_lookback": 15}
    raw["exit_profile"] = {"trail_mode": "HWM_TIERS", "be_trigger_r": 0.7, "be_offset_r": 0.05, "chandelier_atr_mult": 2.0, "time_stop_bars": 0, "weekend_triple_swap_exit": True}
    res = normalize_dsl_setup(raw)
    assert res.ok, res.error
    assert res.normalized["sl_profile"] == {"sl_mode": "SWING_STRUCTURE", "atr_period": 14, "sl_buffer_atr": 0.3, "swing_lookback": 15}
    assert "chandelier_atr_mult" not in res.normalized["exit_profile"]
    assert "STRIPPED_UNUSED_PARAM: exit_profile(HWM_TIERS).chandelier_atr_mult" in res.warnings


def test_unused_out_of_bounds_param_is_stripped_not_rejected():
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["entry_trigger"]["bb_std"] = 9.9  # out of bounds, but SWEEP_RECLAIM never reads it
    res = normalize_dsl_setup(raw)
    assert res.ok, res.error


def test_unknown_keys_rejected():
    for mutate in (
        lambda d: d["entry_trigger"].__setitem__("magic_param", 1),
        lambda d: d["filters"][1].__setitem__("vwap_period", 20),
        lambda d: d["sl_profile"].__setitem__("trail_pips", 5),
        lambda d: d["exit_profile"].__setitem__("hidden_exit", True),
        lambda d: d.__setitem__("leverage", 100),
    ):
        raw = copy.deepcopy(SETUP_10_DSL)
        mutate(raw)
        ok, spec, _, msg = validate_dsl_setup_and_ast(raw)
        assert ok is False and spec is None
        assert msg.startswith("DSL_UNKNOWN_KEY"), msg


def test_session_conflicts_rejected_for_new_dsl():
    # Restrictive session_window + SESSION_FILTER -> two sources -> reject
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["session_window"] = "LONDON"
    ok, _, _, msg = validate_dsl_setup_and_ast(raw)
    assert ok is False and msg.startswith("DSL_SESSION_CONFLICT") and "exactly one place" in msg

    # Two SESSION_FILTERs -> reject
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["filters"].append({"kind": "SESSION_FILTER", "allowed_sessions": ["ASIA"]})
    ok, _, _, msg = validate_dsl_setup_and_ast(raw)
    assert ok is False and "at most one SESSION_FILTER" in msg

    # SESSION_FILTER without an explicit non-empty list -> reject
    for sf in ({"kind": "SESSION_FILTER"}, {"kind": "SESSION_FILTER", "allowed_sessions": []}):
        raw = copy.deepcopy(SETUP_10_DSL)
        raw["filters"][0] = sf
        ok, _, _, msg = validate_dsl_setup_and_ast(raw)
        assert ok is False and "non-empty allowed_sessions" in msg


def test_session_single_source_normalization():
    # allowed_sessions on a non-SESSION filter is stripped; session_window alone is the source
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["session_window"] = "NY"
    raw["filters"] = [{"kind": "BODY_STRENGTH", "min_body_ratio": 0.4, "allowed_sessions": ["ASIA"]}]
    res = normalize_dsl_setup(raw)
    assert res.ok, res.error
    assert res.normalized["filters"] == [{"kind": "BODY_STRENGTH", "min_body_ratio": 0.4}]
    plain = describe_dsl_plain_english(res.spec)
    assert plain.count("Session=") == 1 and "Session=NY" in plain and "ASIA" not in plain


def test_legacy_conflicting_family_still_loads_with_warnings():
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["session_window"] = "LONDON"  # legacy conflict: both sources restrict
    res = normalize_dsl_setup(raw, legacy=True)
    assert res.ok, res.error
    assert any(w.startswith("LEGACY_DSL_SESSION_CONFLICT") for w in res.warnings)
    assert res.logic_hash == _legacy_hash(raw)
    plain = describe_dsl_plain_english(res.spec)
    assert plain.count("Session=") == 1 and "window LONDON" in plain


def test_unused_param_values_do_not_change_normalized_dsl():
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["entry_trigger"]["trend_ema"] = 200  # unused by SWEEP_RECLAIM
    res_unused = normalize_dsl_setup(raw)
    res_base = normalize_dsl_setup(copy.deepcopy(SETUP_10_DSL))
    assert res_unused.ok and res_base.ok
    assert res_unused.normalized == res_base.normalized
    assert res_unused.logic_hash == res_base.logic_hash


def _make_client(db_session) -> TestClient:
    test_app = create_app(enable_lifespan_tasks=False)
    test_app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(test_app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})


def test_legacy_stored_family_loads_hydrates_and_api_returns_normalized(db_session):
    # Stored the way the old code stored it: full model_dump (every param of every kind).
    legacy_dump = SetupDSLSpec.model_validate(copy.deepcopy(SETUP_10_DSL)).model_dump()
    legacy_hash = compute_dsl_logic_hash(SetupDSLSpec.model_validate(legacy_dump))
    family_id = make_dsl_family_id(legacy_hash)

    db_session.query(AIInventedSetup).filter(AIInventedSetup.family_id == family_id).delete()
    db_session.commit()
    row = AIInventedSetup(
        family_id=family_id,
        logic_hash=legacy_hash,
        name=legacy_dump["name"],
        symbol_scope="OILCASH#",
        asset_class="COMMODITY",
        dsl_json=json.dumps(legacy_dump, sort_keys=True),
        plain_english_logic="old text + Filters: Sessions: LONDON/NY/LONDON_NY_OVERLAP · Session=ALL",
        rationale=legacy_dump["rationale"],
        llm_model="gemini-3.6-flash",
        source="LLM_NEW_SETUP",
        status="ACTIVE",
        created_at_utc=now_utc(),
        updated_at_utc=now_utc(),
    )
    db_session.add(row)
    db_session.commit()

    # Re-normalizing the stored legacy dump keeps the same hash/id
    res = normalize_dsl_setup(json.loads(row.dsl_json), legacy=True)
    assert res.ok and res.logic_hash == legacy_hash

    adapter = hydrate_invented_setup_adapter(db_session, family_id)
    assert adapter is not None and adapter.id == family_id

    client = _make_client(db_session)
    resp = client.get("/api/ai-research/setups")
    assert resp.status_code == 200
    item = next(i for i in resp.json()["items"] if i["family_id"] == family_id)
    for key, expected in EXPECTED_SETUP_10_NORMALIZED_BLOCKS.items():
        assert item["dsl"][key] == expected, key
    assert item["dsl_warnings"]
    assert item["plain_english_logic"].count("Session=") == 1
    assert "Sessions:" not in item["plain_english_logic"]


# ------------------------------------------------------------------------------
# Review fixes, SWING_TARGET take-profit, and effective-session DONT rules
# ------------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

import pandas as pd  # noqa: E402

from backend.app.execution.strategy_adapters import STRATEGY_REGISTRY, register_dynamic_strategy  # noqa: E402
from backend.app.execution.strategy_protocol import Signal  # noqa: E402
from backend.app.execution.trade_rules import TPRuleConfig, compute_targets  # noqa: E402
from backend.app.strategy_factory.setup_dsl import (  # noqa: E402
    DSLStrategyAdapter,
    canonical_dsl_logic_payload,
    dsl_effective_sessions,
)
from backend.app.strategy_factory.strategy_generator import (  # noqa: E402
    _dsl_spec_to_combination_spec,
    evaluate_operator_dont_rules,
)


def test_setup_10_family_id_matches_live_id_golden():
    res = normalize_dsl_setup(copy.deepcopy(SETUP_10_DSL))
    assert make_dsl_family_id(res.logic_hash) == "ai_dsl_33daae7991"


def test_null_filters_and_lowercase_sessions():
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["filters"] = None
    res = normalize_dsl_setup(raw)
    assert res.ok, res.error
    assert res.normalized["filters"] == []

    raw = copy.deepcopy(SETUP_10_DSL)
    raw["session_window"] = "all"  # wrong case -> schema error, not a misleading session conflict
    ok, _, _, msg = validate_dsl_setup_and_ast(raw)
    assert ok is False and msg.startswith("DSL_SCHEMA_ERROR")


def test_legacy_empty_session_filter_loads_and_renders_none():
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["filters"][0]["allowed_sessions"] = []
    res = normalize_dsl_setup(raw, legacy=True)
    assert res.ok and any("non-empty allowed_sessions" in w for w in res.warnings)
    assert "Session=NONE" in describe_dsl_plain_english(res.spec)
    assert dsl_effective_sessions(res.spec) == []


# ---- SWING_TARGET ----

def _swing_bars() -> pd.DataFrame:
    # 30 closed bars around 100 with one clear pivot high (106) and pivot low (94) inside the last 20.
    highs = [101.0] * 30
    lows = [99.0] * 30
    highs[20] = 106.0
    lows[24] = 94.0
    t0 = pd.Timestamp("2026-01-05T08:00:00Z")
    return pd.DataFrame(
        {
            "time": [t0 + pd.Timedelta(hours=i) for i in range(30)],
            "open": [100.0] * 30,
            "high": highs,
            "low": lows,
            "close": [100.0] * 30,
        }
    )


def _sig(direction: str) -> Signal:
    return Signal(direction=direction, entry_type="MARKET", entry_price=100.0, invalidation_price=98.0 if direction == "BUY" else 102.0, reason="t", mode="SWING")


def test_swing_target_uses_recent_opposing_swing_and_falls_back_to_fixed_r():
    bars = {"H1": _swing_bars()}
    cfg = TPRuleConfig(tp_mode="SWING_TARGET", tp1_r=1.5, tp2_r=4.0, partial_pct_at_tp1=50, swing_target_lookback=20, swing_tf="H1")

    buy = compute_targets(_sig("BUY"), 100.0, 98.0, bars, {}, cfg, digits=2)
    assert buy["tp1"] == 106.0  # swing high beyond entry
    assert buy["tp2"] == 108.0  # tp2_r (4R) since it is beyond the swing

    sell = compute_targets(_sig("SELL"), 100.0, 102.0, bars, {}, cfg, digits=2)
    assert sell["tp1"] == 94.0
    assert sell["tp2"] == 92.0

    # No swing beyond entry (entry above the swing high) -> fixed-R fallback
    hi_buy = compute_targets(_sig("BUY"), 107.0, 105.0, bars, {}, cfg, digits=2)
    assert hi_buy["tp1"] == 110.0 and hi_buy["tp2"] == 115.0

    # Swing outside the lookback window -> fallback
    short = TPRuleConfig(tp_mode="SWING_TARGET", tp1_r=1.5, tp2_r=4.0, swing_target_lookback=5, swing_tf="H1")
    assert compute_targets(_sig("BUY"), 100.0, 98.0, bars, {}, short, digits=2)["tp1"] == 103.0

    # TP2 is never inside TP1: a far swing beyond tp2_r pulls TP2 out to it
    near = TPRuleConfig(tp_mode="SWING_TARGET", tp1_r=1.0, tp2_r=1.5, swing_target_lookback=20, swing_tf="H1")
    far = compute_targets(_sig("BUY"), 100.0, 98.0, bars, {}, near, digits=2)
    assert far["tp1"] == 106.0 and far["tp2"] == 106.0


def test_swing_target_is_causal():
    bars = _swing_bars()
    cfg = TPRuleConfig(tp_mode="SWING_TARGET", tp1_r=1.5, tp2_r=4.0, swing_target_lookback=20, swing_tf="H1")
    base = compute_targets(_sig("BUY"), 100.0, 98.0, {"H1": bars}, {}, cfg, digits=2)
    extended = pd.concat([bars, bars.tail(5).assign(high=500.0)], ignore_index=True)
    # Passing only the past bars (as the worker does) must give identical targets
    again = compute_targets(_sig("BUY"), 100.0, 98.0, {"H1": extended.iloc[: len(bars)]}, {}, cfg, digits=2)
    assert (base["tp1"], base["tp2"]) == (again["tp1"], again["tp2"])


def test_swing_target_dsl_allowlist_hash_and_combo_mapping():
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["tp_profile"] = {"tp_mode": "SWING_TARGET", "tp1_r": 1.4, "tp2_r": 2.8, "partial_pct_at_tp1": 50}
    legacy = normalize_dsl_setup(raw)
    assert legacy.ok, legacy.error
    # Legacy SWING_TARGET (no lookback key) hashes exactly as before the field existed
    assert "swing_target_lookback" not in canonical_dsl_logic_payload(legacy.spec)["tp_profile"]
    assert legacy.normalized["tp_profile"]["swing_target_lookback"] == 20

    raw30 = copy.deepcopy(raw)
    raw30["tp_profile"]["swing_target_lookback"] = 30
    r30 = normalize_dsl_setup(raw30)
    assert r30.ok and r30.logic_hash != legacy.logic_hash
    assert "TP1=last opposing swing within 30 bars (fallback 1.4R)" in describe_dsl_plain_english(r30.spec)

    combo = _dsl_spec_to_combination_spec(r30.spec, make_dsl_family_id(r30.logic_hash))
    assert combo.tp_rule["swing_target_lookback"] == 30 and combo.tp_rule["swing_tf"] == "H1"

    # On FIXED_R the key is unused -> stripped, hash unaffected, combo unchanged
    fixed = copy.deepcopy(SETUP_10_DSL)
    fixed["tp_profile"]["swing_target_lookback"] = 30
    rf = normalize_dsl_setup(fixed)
    assert rf.ok and "swing_target_lookback" not in rf.normalized["tp_profile"]
    assert "STRIPPED_UNUSED_PARAM: tp_profile(FIXED_R).swing_target_lookback" in rf.warnings
    assert make_dsl_family_id(rf.logic_hash) == "ai_dsl_33daae7991"
    assert "swing_target_lookback" not in _dsl_spec_to_combination_spec(rf.spec, "x").tp_rule


# ---- DONT rules on the effective session set ----

def _dont(rule_id: int, *, scope_session: str = "ALL", text: str = "operator veto", scope_pair: str = "ALL"):
    return SimpleNamespace(
        id=rule_id, active=True, rule_type="DONT", scope_pair=scope_pair, scope_setup="ALL",
        scope_session=scope_session, matcher_json=None, rule_text=text,
    )


def _setup10_combo():
    res = normalize_dsl_setup(copy.deepcopy(SETUP_10_DSL))
    fam = make_dsl_family_id(res.logic_hash)
    return res.spec, _dsl_spec_to_combination_spec(res.spec, fam)


def test_dont_session_rule_no_longer_overblocks_session_filter_family():
    spec, combo = _setup10_combo()
    eff = dsl_effective_sessions(spec)
    assert eff == ["LONDON", "NY", "LONDON_NY_OVERLAP"]

    # Before the fix session_window=ALL made this ASIA rule block the family.
    blocked, _, _ = evaluate_operator_dont_rules(combo, [_dont(1, scope_session="ASIA")], effective_sessions=eff)
    assert blocked is False
    blocked, _, _ = evaluate_operator_dont_rules(combo, [_dont(2, text="never trade the asian session")], effective_sessions=eff)
    assert blocked is False

    # Registry path (as research_scheduler uses after hydrating the family): same answer.
    adapter = DSLStrategyAdapter(spec, logic_hash=normalize_dsl_setup(copy.deepcopy(SETUP_10_DSL)).logic_hash)
    had_prior = STRATEGY_REGISTRY.get(adapter.id)
    register_dynamic_strategy(adapter)
    try:
        blocked, _, _ = evaluate_operator_dont_rules(combo, [_dont(3, scope_session="ASIA")])
        assert blocked is False
    finally:
        if had_prior is None:
            STRATEGY_REGISTRY.pop(adapter.id, None)
        else:
            STRATEGY_REGISTRY[adapter.id] = had_prior


def test_dont_session_rule_still_blocks_effective_sessions():
    spec, combo = _setup10_combo()
    eff = dsl_effective_sessions(spec)
    for rule in (
        _dont(10, scope_session="LONDON"),
        _dont(11, scope_session="NY"),
        _dont(12, text="no trades during new york"),
        _dont(13, scope_session="LONDON_NY_OVERLAP"),
    ):
        blocked, reason, rid = evaluate_operator_dont_rules(combo, [rule], effective_sessions=eff)
        assert blocked is True and rid == rule.id, rule

    # Plain session_window families keep their previous behaviour
    raw = copy.deepcopy(SETUP_10_DSL)
    raw["session_window"] = "ASIA"
    raw["filters"] = [{"kind": "BODY_STRENGTH", "min_body_ratio": 0.35}]
    r = normalize_dsl_setup(raw)
    c = _dsl_spec_to_combination_spec(r.spec, "ai_dsl_test_asia")
    assert evaluate_operator_dont_rules(c, [_dont(20, scope_session="ASIA")])[0] is True
    assert evaluate_operator_dont_rules(c, [_dont(21, scope_session="LONDON")])[0] is False
