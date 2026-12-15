"""Acceptance Tests for AI-Invented Setup Families (Building-Block DSL — Zero Free Code).

Covers:
  1. Building-Block DSL schema + AST validation, zero free code, and empirical no-lookahead check.
  2. Canonical logic-hash deduplication (identical logic under different names -> DEDUPED, 0 trials).
  3. Full Phase 4 Factory execution with `source=LLM_NEW_SETUP`, global DSR trial counting,
     zero promotions on random-walk data, and strict Never-Auto-LIVE enforcement.
  4. Setups API (`GET /api/ai-research/setups`) with plain-English logic + per-pair trades/PF/expectancy,
     plus Keep / Ban -> auto-created active DONT `OperatorRule` blocking future re-tests.
  5. Configurable 30% New Setups / 70% Tuning budget split (`choose_cycle_mode`).
  6. AST isolation check ensuring `setup_dsl.py` has zero MT5/broker/live-DB imports.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from backend.app.api.server import create_app
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    AIInventedSetup,
    AIStrategyProposal,
    CombinationLifecycle,
    FactoryRun,
    OperatorRule,
)
from backend.app.db.session import get_db
from backend.app.strategy_factory.data_vault import HoldoutVault
from backend.app.strategy_factory.factory import FORBIDDEN_FACTORY_STATUSES, FactoryValidationConfig
from backend.app.strategy_factory.promotion_manager import ManualApprovalRequiredError, promotion_manager
from backend.app.strategy_factory.research_scheduler import (
    AIResearchScheduler,
    choose_cycle_mode,
    get_global_trials_total,
    get_or_create_research_config,
)
from backend.app.strategy_factory.setup_dsl import (
    compute_dsl_logic_hash,
    describe_dsl_plain_english,
    validate_dsl_ast,
    validate_dsl_setup_and_ast,
    verify_dsl_no_lookahead,
)
from backend.app.strategy_factory.strategy_generator import StrategyGenerator
from backend.tests.synthetic_generators import generate_random_walk_ohlcv


def _make_client(db_session) -> TestClient:
    test_app = create_app(enable_lifespan_tasks=False)
    test_app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(test_app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})


def _sample_valid_dsl(name: str = "Gold Sweep ADX Reversal", symbol: str = "GOLD#") -> dict:
    return {
        "name": name,
        "symbol": symbol,
        "signal_tf": "H1",
        "htf_filter": "H4",
        "session_window": "ALL",
        "entry_type": "MARKET",
        "mode": "SCALP",
        "entry_trigger": {"kind": "SWEEP_RECLAIM", "lookback": 18, "wick_ratio_min": 0.35},
        "filters": [
            {"kind": "ADX_MIN", "period": 14, "min_adx": 16.0},
            {"kind": "BODY_STRENGTH", "min_body_ratio": 0.30},
        ],
        "sl_profile": {
            "sl_mode": "ATR_MULT",
            "atr_period": 14,
            "atr_mult": 1.5,
            "sl_buffer_atr": 0.20,
            "swing_lookback": 12,
        },
        "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.8, "partial_pct_at_tp1": 50},
        "exit_profile": {
            "trail_mode": "ATR_CHANDELIER",
            "be_trigger_r": 0.80,
            "be_offset_r": 0.05,
            "chandelier_atr_mult": 2.2,
            "time_stop_bars": 0,
            "weekend_triple_swap_exit": True,
        },
        "rationale": "Capture institutional liquidity sweeps with ADX confirmation and chandelier trail.",
    }


def test_dsl_schema_ast_validation_rejects_free_code_and_verifies_no_lookahead():
    # 1. Valid Building-Block DSL passes schema + AST + empirical no-lookahead verification
    raw = _sample_valid_dsl()
    ok, spec, lhash, msg = validate_dsl_setup_and_ast(raw)
    assert ok is True, msg
    assert spec is not None and len(lhash) == 64

    ok_nl, nl_msg = verify_dsl_no_lookahead(spec)
    assert ok_nl is True, nl_msg

    plain = describe_dsl_plain_english(spec)
    assert "sweeps 18-bar extreme" in plain
    assert "ADX(14)" in plain
    assert "ATR_CHANDELIER" in plain

    # 2. Free-form code fields MUST be rejected unconditionally
    with_code = dict(raw, python_code="import os; os.system('echo pwn')")
    ok_code, _, _, msg_code = validate_dsl_setup_and_ast(with_code)
    assert ok_code is False and "DSL_NO_FREE_CODE" in msg_code

    # 3. Unknown fields & invalid parameter bounds rejected by strict Pydantic schema
    bad_ema = dict(raw, entry_trigger={"kind": "EMA_CROSS", "fast_ema": 30, "slow_ema": 10})
    ok_ema, _, _, _ = validate_dsl_setup_and_ast(bad_ema)
    assert ok_ema is False

    bad_rr = dict(raw, tp_profile={"tp_mode": "FIXED_R", "tp1_r": 3.0, "tp2_r": 1.5, "partial_pct_at_tp1": 50})
    ok_rr, _, _, _ = validate_dsl_setup_and_ast(bad_rr)
    assert ok_rr is False

    # 4. AST validator rejects arbitrary calls, imports, and future/shift kwargs
    ok_a1, _ = validate_dsl_ast("__import__('os').system('dir')")
    assert ok_a1 is False
    ok_a2, _ = validate_dsl_ast("trigger_ema_cross(shift=-1)")
    assert ok_a2 is False
    ok_a3, _ = validate_dsl_ast("trigger_ema_cross(fast_ema=8, slow_ema=21) and filter_adx_min(period=14, min_adx=20.0)")
    assert ok_a3 is True


def test_dsl_logic_hash_deduplicates_identical_logic_with_different_names(db_session):
    raw_a = _sample_valid_dsl(name="Alpha Sweep Name A")
    raw_b = _sample_valid_dsl(name="Completely Different Name B")
    raw_b["rationale"] = "Totally rewritten marketing rationale"

    ok_a, spec_a, hash_a, _ = validate_dsl_setup_and_ast(raw_a)
    ok_b, spec_b, hash_b, _ = validate_dsl_setup_and_ast(raw_b)
    assert ok_a and ok_b and hash_a == hash_b
    assert compute_dsl_logic_hash(spec_a) == compute_dsl_logic_hash(spec_b)

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    runs_before = db_session.query(FactoryRun).count()

    # 1st cycle creates the invented setup family & queues proposal (force_execute=False)
    out1 = ai_sched.run_single_cycle(db_session, override_dsl_raw=raw_a, force_execute=False)
    assert out1["status"] == "QUEUED_FOR_REVIEW"
    assert out1["cycle_mode"] == "NEW_SETUP"
    assert out1["invented_setup_id"] is not None

    # 2nd cycle with DIFFERENT name/rationale but SAME logic -> DEDUPED, 0 trials consumed!
    out2 = ai_sched.run_single_cycle(db_session, override_dsl_raw=raw_b, force_execute=True)
    assert out2["status"] == "DEDUPED"
    assert out2["trials_consumed"] == 0
    assert "DSL_LOGIC_DUPLICATE" in (out2.get("reason") or "")
    assert db_session.query(FactoryRun).count() == runs_before


def test_llm_new_setup_runs_phase4_factory_counts_global_dsr_trials_and_never_auto_live(db_session):
    df_rw = generate_random_walk_ohlcv(n_bars=1200, freq_min=60, seed=404, start_price=2500.0)
    vault = HoldoutVault.from_dataframe(df_rw, symbol="GOLD#", timeframe="H1")
    fcfg = FactoryValidationConfig(
        optuna_trials_per_top=0,
        optuna_top_k=0,
        max_workers=1,
        count_global_trials=True,
    )

    dsl_raw = _sample_valid_dsl(name="RW EMA Cross Test", symbol="GOLD#")
    dsl_raw["entry_trigger"] = {"kind": "EMA_CROSS", "fast_ema": 7, "slow_ema": 21}
    dsl_raw["filters"] = []

    class _FakeLLMClient:
        class models:
            @staticmethod
            def generate_content(model, contents, config=None):
                return SimpleNamespace(
                    text=json.dumps(dsl_raw),
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=400,
                        candidates_token_count=200,
                        thoughts_token_count=0,
                        cached_content_token_count=0,
                        total_token_count=600,
                    ),
                )

    trials_before = get_global_trials_total(db_session)
    cfg = get_or_create_research_config(db_session)
    cfg.daily_trial_budget = 50
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.timeframes_json = json.dumps(["H1"])
    db_session.commit()

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=True, timeout_sec=5.0))
    with patch(
        "backend.app.ai_brain.gemini_supervisor.gemini_supervisor.get_client",
        return_value=(_FakeLLMClient(), "gemini-3.6-flash"),
    ):
        res = ai_sched.run_single_cycle(
            db_session,
            vault_override=vault,
            factory_config=fcfg,
            cycle_mode="NEW_SETUP",
            force_execute=True,
        )

    assert res["status"] == "TESTED", f"Unexpected factory result: {res}"
    assert res["cycle_mode"] == "NEW_SETUP"
    assert res["passed"] is False  # Random walk MUST produce zero promotions!
    assert get_global_trials_total(db_session) > trials_before  # Trials counted toward global DSR!

    prop = db_session.query(AIStrategyProposal).filter_by(id=res["proposal_id"]).first()
    assert prop is not None
    assert prop.created_by == "LLM_NEW_SETUP"
    assert prop.llm_model == "gemini-3.6-flash"

    # Hard Never-Auto-LIVE check: zero combinations in SHADOW/DEMO/LIVE_SMALL/LIVE
    forbidden = (
        db_session.query(CombinationLifecycle)
        .filter(
            CombinationLifecycle.combination_id == prop.combination_id,
            CombinationLifecycle.status.in_(list(FORBIDDEN_FACTORY_STATUSES)),
        )
        .count()
    )
    assert forbidden == 0

    # Even attempting direct promotion to LIVE without manual approval MUST raise ManualApprovalRequiredError
    if prop.combination_id:
        with pytest.raises((ManualApprovalRequiredError, ValueError)):
            promotion_manager.promote_combination(
                db_session,
                combination_id=prop.combination_id,
                target_status="LIVE",
                approved_by="ai_lab",
                manual_approval=False,
            )


def test_setups_tab_api_keep_and_ban_creates_active_dont_rule_and_blocks_retest(db_session):
    dsl_raw = _sample_valid_dsl(name="London Inside Bar Breakout", symbol="EURUSD#")
    dsl_raw["entry_trigger"] = {"kind": "INSIDE_BAR_BREAKOUT", "min_mother_atr_mult": 0.9}
    dsl_raw["filters"] = [{"kind": "HTF_EMA_TREND", "ema_period": 50}]

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    out = ai_sched.run_single_cycle(db_session, override_dsl_raw=dsl_raw, force_execute=False)
    assert out["status"] == "QUEUED_FOR_REVIEW"
    setup_id = out["invented_setup_id"]
    assert setup_id is not None

    client = _make_client(db_session)

    # 1. GET /api/ai-research/setups exposes plain-English logic + metadata
    r_list = client.get("/api/ai-research/setups")
    assert r_list.status_code == 200
    items = r_list.json()["items"]
    found = next((x for x in items if x["id"] == setup_id), None)
    assert found is not None
    assert found["source"] == "LLM_NEW_SETUP"
    assert "Inside bar breaks mother candle" in found["plain_english_logic"]

    # 2. KEEP marks family KEPT
    r_keep = client.post(
        f"/api/ai-research/setups/{setup_id}/decision",
        json={"action": "KEEP", "decided_by": "Tushar"},
    )
    assert r_keep.status_code == 200
    assert r_keep.json()["status"] == "KEPT"

    # 3. BAN marks family BANNED and auto-creates an active, confirmed DONT OperatorRule
    r_ban = client.post(
        f"/api/ai-research/setups/{setup_id}/decision",
        json={"action": "BAN", "reason": "Too choppy on EURUSD", "decided_by": "Tushar"},
    )
    assert r_ban.status_code == 200
    ban_body = r_ban.json()
    assert ban_body["status"] == "BANNED"
    rule_id = ban_body["operator_rule"]["id"]
    rule_row = db_session.query(OperatorRule).filter_by(id=rule_id).first()
    assert rule_row is not None and rule_row.rule_type == "DONT" and rule_row.active is True

    # 4. Re-proposing identical banned logic is immediately filtered (0 trials!)
    out_retest = ai_sched.run_single_cycle(db_session, override_dsl_raw=dsl_raw, force_execute=True)
    assert out_retest["status"] == "FILTERED_BY_RULE"
    assert out_retest["trials_consumed"] == 0
    assert "BANNED_SETUP_FAMILY" in (out_retest.get("reason") or "")


def test_configurable_budget_split_30_new_70_tune(db_session):
    cfg = get_or_create_research_config(db_session)
    # Clear today's proposals for exact ratio verification (break self-FK parent_id first)
    db_session.query(AIStrategyProposal).update({AIStrategyProposal.parent_id: None}, synchronize_session=False)
    db_session.query(AIStrategyProposal).delete(synchronize_session=False)
    cfg.new_setup_budget_pct = 30
    db_session.commit()

    modes_10: list[str] = []
    now = now_utc()
    for i in range(10):
        m = choose_cycle_mode(db_session, cfg, now_dt=now)
        modes_10.append(m)
        db_session.add(
            AIStrategyProposal(
                proposal_hash=f"{i:064x}",
                symbol="GOLD#",
                timeframe="H1",
                setup_type="ai_dsl_test" if m == "NEW_SETUP" else "ema_pullback_v1",
                strategy_id="ai_dsl_test" if m == "NEW_SETUP" else "ema_pullback_v1",
                spec_json='{"symbol":"GOLD#"}',
                rationale=f"cycle {i}",
                status="TESTED",
                operator_review_status="PENDING",
                created_by="LLM_NEW_SETUP" if m == "NEW_SETUP" else "LLM",
                llm_model="gemini-3.6-flash",
                created_at_utc=now,
                updated_at_utc=now,
            )
        )
        db_session.commit()

    assert modes_10.count("NEW_SETUP") == 3
    assert modes_10.count("TUNE") == 7

    # Edge bounds: 0% -> always TUNE, 100% -> always NEW_SETUP
    cfg.new_setup_budget_pct = 0
    assert choose_cycle_mode(db_session, cfg, now_dt=now) == "TUNE"
    cfg.new_setup_budget_pct = 100
    assert choose_cycle_mode(db_session, cfg, now_dt=now) == "NEW_SETUP"


def test_setup_dsl_module_has_zero_broker_or_live_db_imports():
    dsl_path = Path(__file__).resolve().parents[1] / "app" / "strategy_factory" / "setup_dsl.py"
    tree = ast.parse(dsl_path.read_text(encoding="utf-8"))
    forbidden = ("mt5_bridge", "mt5_actor", "order_executor", "MetaTrader5", "backend.app.db.session")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(f in alias.name for f in forbidden), f"Forbidden import {alias.name} in setup_dsl.py"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(f in mod for f in forbidden), f"Forbidden import from {mod} in setup_dsl.py"
