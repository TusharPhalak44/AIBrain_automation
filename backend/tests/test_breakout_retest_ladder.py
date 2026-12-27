"""Breakout-retest strategies: causal retest entry, swing-by-swing targets, exits, and DEMO-only activation."""

import json
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backend.app.core.clock_sync import now_utc
from backend.app.data_layer.bar_store import drop_repeated_overlapping_bars
from backend.app.db.models import (
    AIResearchConfig,
    AppSettings,
    Combination,
    CombinationLifecycle,
    StrategyWallet,
)
from backend.app.execution.exit_profiles import (
    ExitProfileConfig,
    PositionState,
    ladder_floor_sl,
    ladder_leg_lots,
    step_exit_profile,
)
from backend.app.execution.trade_rules import compute_swing_ladder
from backend.app.strategy_factory import breakout_retest as br
from backend.app.strategy_factory.setup_dsl import (
    DSLStrategyAdapter,
    normalize_dsl_setup,
    verify_dsl_no_lookahead,
)


def _spec(**trigger):
    raw = br.build_template("GOLD#", "H1", "TREND")
    raw["entry_trigger"].update(trigger)
    res = normalize_dsl_setup(raw)
    assert res.ok, res.error
    return res.spec


def _bars(rows):
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
    df["time"] = pd.date_range("2026-01-05", periods=len(df), freq="h", tz="UTC")
    df["volume"] = 100.0
    return df


def _retest_rows():
    rows = [(99.5, 100.0, 99.0, 99.5)] * 30
    rows += [(99.6, 102.2, 99.5, 102.0)]  # closes above the 100.0 high
    rows += [(102.0, 103.0, 101.5, 102.5), (102.4, 102.8, 101.4, 101.6)]  # stays away from the level
    return rows


@pytest.mark.parametrize("sell", [False, True])
def test_retest_signals_once_on_first_hold(sell):
    ad = DSLStrategyAdapter(_spec(lookback=20, retest_bars=10, atr_zone_mult=0.3))
    want = "SELL" if sell else "BUY"

    def sig(rows):
        if sell:
            rows = [(200 - o, 200 - lo, 200 - h, 200 - c) for o, h, lo, c in rows]
        return ad._breakout_retest(_bars(rows), 1.0, 20)

    base = _retest_rows()
    hold = (100.4, 101.2, 100.1, 101.0)
    assert sig(base) is None
    assert sig(base + [hold]) == want
    assert sig(base + [(100.6, 101.0, 99.0, 99.4)]) is None  # level lost
    assert sig(base + [hold, (101.0, 101.5, 100.2, 101.3)]) is None  # second touch is not the first retest


def test_templates_are_valid_causal_and_unique():
    hashes = set()
    for base in br.CONFIRMATION_STYLES:
        for v in range(br.template_count(base)):
            res = normalize_dsl_setup(br.build_template("GOLD#", "H1", base, v))
            assert res.ok, res.error
            assert res.spec.tp_profile.tp_mode == "SWING_LADDER"
            hashes.add(res.logic_hash)
        ok, msg = verify_dsl_no_lookahead(res.spec)
        assert ok, msg
    assert len(hashes) == sum(br.template_count(b) for b in br.CONFIRMATION_STYLES)


def test_ladder_fields_do_not_change_existing_hashes():
    raw = br.build_template("GOLD#", "H1", "TREND")
    raw["tp_profile"] = {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.8, "partial_pct_at_tp1": 50}
    raw["entry_trigger"] = {"kind": "RANGE_BREAKOUT", "lookback": 20}
    from backend.app.strategy_factory.setup_dsl import _canonical_tp_dict

    spec = normalize_dsl_setup(raw).spec
    assert not any(k.startswith("ladder_") for k in _canonical_tp_dict(spec.tp_profile))


def test_swing_ladder_targets_ascend_beyond_entry():
    x = np.arange(160)
    mid = 100 + 6 * np.sin(x / 6.0) - x * 0.02
    df = _bars([(m, m + 0.5, m - 0.5, m) for m in mid])
    entry = float(mid[-1])
    for is_buy in (True, False):
        t = compute_swing_ladder(
            df, is_buy, entry, 1.0, min_first_dist=1.2, fallback_first_r=1.5, max_targets=4, lookback=150, min_gap_r=0.7
        )
        dist = [(p - entry) if is_buy else (entry - p) for p in t]
        assert len(t) >= 2 and dist[0] >= 1.2 - 1e-9
        assert all(b - a >= 0.7 - 1e-9 for a, b in zip(dist, dist[1:]))


def _state(lots=0.04, **kw):
    base = dict(
        direction="BUY", entry_price=100.0, initial_sl=90.0, current_sl=90.0, tp1=115.0, tp2=145.0,
        initial_lots=lots, lots=lots, targets=[115.0, 125.0, 135.0, 145.0],
    )
    base.update(kw)
    return PositionState(**base)


def _step(st, high, low, close):
    cfg = ExitProfileConfig(trail_mode="NONE", be_trigger_r=9.0, be_offset_r=0.05)
    bar = {"open": low, "high": high, "low": low, "close": close}
    return step_exit_profile(st, bar, None, cfg, digits=2)


def test_ladder_scales_out_and_stop_follows_one_target_behind():
    st = _state()
    r = _step(st, 116, 101, 115.5)
    assert r.partial_fills == [(0.01, 115.0)] and st.targets_hit == 1 and st.current_sl == pytest.approx(100.5)
    r = _step(st, 136, 116, 135.5)  # two targets in one bar
    assert [p for _, p in r.partial_fills] == [125.0, 135.0] and st.current_sl == 125.0
    r = _step(st, 146, 134, 145)
    assert r.exit_reason == "TP_HIT" and r.exit_price == 145.0 and r.closed_lots == pytest.approx(0.01)


def test_ladder_with_minimum_lot_only_moves_the_stop():
    st = _state(lots=0.01)
    r = _step(st, 126, 101, 125.5)
    assert r.partial_fills == [] and st.lots == 0.01 and st.current_sl == 115.0
    assert ladder_leg_lots(0.03, 0.01, 4) == 0.0


def test_ladder_reversal_inside_the_bar_exits_at_the_new_stop():
    r = _step(_state(), 126, 101, 110)
    assert r.sl_hit and r.exit_price == 115.0 and r.closed_lots == pytest.approx(0.02)


def test_floor_never_applies_before_first_target():
    assert ladder_floor_sl(_state(), ExitProfileConfig()) is None


def test_repeated_h4_copies_are_dropped():
    t0 = pd.Timestamp("2026-03-02 02:00", tz="UTC")
    rows = []
    for i in range(6):
        for shift in (0, 1):
            rows.append(dict(time=t0 + pd.Timedelta(hours=4 * i + shift), open=i, high=i + 2, low=i - 1, close=i + 1, volume=1))
    df = pd.DataFrame(rows)
    df["time_utc"] = df["time"]
    assert len(drop_repeated_overlapping_bars(df, "H4")) == 6
    assert len(drop_repeated_overlapping_bars(df, "H1")) == 12


def test_enforce_focus_rewrites_off_topic_answers():
    out = br.enforce_focus(
        {"symbol": "EURUSD#", "entry_type": "BUY_STOP", "entry_trigger": {"kind": "EMA_CROSS"}, "tp_profile": {"tp_mode": "FIXED_R"}},
        symbol="SILVER#",
        timeframe="M15",
    )
    assert (out["symbol"], out["signal_tf"], out["entry_type"]) == ("SILVER#", "M15", "MARKET")
    assert out["entry_trigger"]["kind"] == "BREAKOUT_RETEST" and out["tp_profile"]["tp_mode"] == "SWING_LADDER"


# ------------------------------------------------------------------ DEMO activation


def _passed_row(db, tag):
    from backend.app.strategy_factory.strategy_generator import _dsl_spec_to_combination_spec

    spec = _dsl_spec_to_combination_spec(_spec(), f"ai_dsl_{tag}")
    combo = Combination(
        combo_hash=f"ladder_{tag}", strategy_id=spec.strategy_id, symbol="GOLD#", signal_tf="H1", trigger_tf="H1",
        session_window="ALL", params_json="{}", days_json="[0,1,2,3,4]",
        entry_rule_json="{}", sl_rule_json=json.dumps(spec.sl_rule), tp_rule_json=json.dumps(spec.tp_rule),
        exit_profile_json=json.dumps(spec.exit_profile),
    )
    db.add(combo)
    db.flush()
    db.add(CombinationLifecycle(combination_id=combo.id, status="BACKTEST_PASSED"))
    row = StrategyWallet(
        combination_id=combo.id, symbol="GOLD#", timeframe="H1", strategy_id=spec.strategy_id, dsl_hash=f"h_{tag}",
        name="t", spec_json="{}", status="DEMO_ACTIVE", demo_enabled=True, live_enabled=False,
    )
    db.add(row)
    db.commit()
    return row


def _settings(db, account, auto):
    st = db.query(AppSettings).filter_by(id=1).first() or AppSettings(id=1)
    st.active_account_type = account
    db.add(st)
    cfg = db.query(AIResearchConfig).order_by(AIResearchConfig.id).first() or AIResearchConfig(id=1)
    cfg.auto_demo_enabled = auto
    db.add(cfg)
    db.commit()


def _status(db, row):
    from backend.app.strategy_factory.promotion_manager import get_combination_status

    return get_combination_status(db, row.combination_id)


def test_passed_strategy_starts_on_demo_only(db_session):
    from backend.app.strategy_factory.strategy_wallet import activate_passed_wallet_strategies

    row = _passed_row(db_session, "auto")
    _settings(db_session, "LIVE", True)
    assert activate_passed_wallet_strategies(db_session) == []
    _settings(db_session, "DEMO", False)
    assert activate_passed_wallet_strategies(db_session) == []
    assert _status(db_session, row) == "BACKTEST_PASSED"
    _settings(db_session, "DEMO", True)
    assert row.id in activate_passed_wallet_strategies(db_session)
    assert _status(db_session, row) == "DEMO" and row.live_enabled is False
    assert activate_passed_wallet_strategies(db_session) == []


def test_retired_strategy_leaves_the_lifecycle(db_session):
    from backend.app.strategy_factory.strategy_wallet import record_wallet_retirement, start_wallet_strategy_on_demo

    row = _passed_row(db_session, "retire")
    assert start_wallet_strategy_on_demo(db_session, row, actor="operator")
    row.status, row.demo_enabled = "RETIRED", False
    record_wallet_retirement(db_session, row, actor="operator")
    db_session.commit()
    assert _status(db_session, row) == "RETIRED"
    assert not start_wallet_strategy_on_demo(db_session, row, actor="operator")


def test_paused_strategy_cannot_dispatch(db_session):
    import asyncio
    from unittest.mock import patch

    from backend.app.strategy_factory.promotion_manager import promotion_manager
    from backend.app.strategy_factory.strategy_wallet import start_wallet_strategy_on_demo

    row = _passed_row(db_session, "paused")
    _settings(db_session, "DEMO", True)
    start_wallet_strategy_on_demo(db_session, row, actor="operator")
    row.status, row.demo_enabled = "DEMO_PAUSED", False
    db_session.commit()
    ok = SimpleNamespace(allowed=True, computed_lots=0.01)
    with patch("backend.app.ai_brain.gate_chain.gate_chain.evaluate", return_value=ok):
        out = asyncio.run(
            promotion_manager.dispatch_combination_signal(
                db_session, combination_id=row.combination_id, symbol="GOLD#", direction="BUY",
                entry_price=100.0, sl=90.0, tp1=115.0, tp2=145.0, mode="SWING",
            )
        )
    assert out["status"] == "WALLET_DISABLED" and out["dispatched"] is False


def test_lab_trade_exit_rules_are_read_from_the_trade():
    from backend.app.ai_brain.position_manager import bars_since_open, lab_exit_config, lab_swing_targets

    plain = SimpleNamespace(id=1, exit_profile_json=None, targets_json=None)
    assert lab_exit_config(plain) is None and lab_swing_targets(plain) == []
    lab = SimpleNamespace(id=2, exit_profile_json='{"trail_mode":"SWING_PIVOT","be_trigger_r":1.2}', targets_json="[1.5, 2.0]")
    assert lab_exit_config(lab).be_trigger_r == 1.2 and lab_swing_targets(lab) == [1.5, 2.0]
    assert bars_since_open(None, now_utc() - timedelta(hours=1)) == 0


def test_same_idea_is_tested_on_each_market_once(db_session):
    from backend.app.strategy_factory.strategy_generator import StrategyGenerator

    gen = StrategyGenerator(use_llm=False)

    def make(sym, tf):
        raw = br.build_template(sym, tf, "TREND", 3)
        return gen.generate_new_setup_proposal(
            db_session, target_symbol=sym, target_tf=tf, pairs=[sym], setups=[], selection_reason="t", override_dsl_raw=raw
        )[0]

    first, silver, m15, again = make("GOLD#", "H1"), make("SILVER#", "H1"), make("GOLD#", "M15"), make("SILVER#", "H1")
    assert [p.status for p in (first, silver, m15, again)] == ["PROPOSED", "PROPOSED", "PROPOSED", "DEDUPED"]
    assert len({first.strategy_id, silver.strategy_id, m15.strategy_id}) == 3


def test_template_fallback_walks_through_unused_variants(db_session):
    from backend.app.strategy_factory.strategy_generator import StrategyGenerator

    gen = StrategyGenerator(use_llm=False)
    out = [
        gen.generate_new_setup_proposal(
            db_session, target_symbol="OILCASH#", target_tf="H1", pairs=["OILCASH#"], setups=[], selection_reason="t",
            retest_style="TREND",
        )[0]
        for _ in range(3)
    ]
    assert [p.status for p in out] == ["PROPOSED"] * 3 and len({p.strategy_id for p in out}) == 3


def test_live_manager_scales_out_and_survives_a_restart(db_session):
    import asyncio
    from decimal import Decimal
    from unittest.mock import AsyncMock, patch

    from backend.app.ai_brain.position_manager import PositionManager
    from backend.app.db.models import TradeLedger
    from backend.tests.test_v5_phase3_execution_refactor import _BarReplayFakeMT5

    ticket = 555001
    db_session.query(TradeLedger).filter(TradeLedger.position_id == ticket).delete()
    trade = TradeLedger(
        position_id=ticket, symbol="GOLD#", direction="BUY", mode="SWING", status="OPEN",
        entry_price=Decimal("2600"), sl=Decimal("2590"), initial_sl=Decimal("2590"), tp1=Decimal("2615"), tp2=Decimal("2645"),
        lots=Decimal("0.04"), initial_lots=Decimal("0.04"), opened_at_utc=now_utc(), signal_tf="H1",
        targets_json="[2615, 2625, 2635, 2645]",
        exit_profile_json='{"trail_mode":"NONE","be_trigger_r":9,"weekend_triple_swap_exit":false}',
    )
    db_session.add(trade)
    db_session.commit()
    fake = _BarReplayFakeMT5("GOLD#", ticket, "BUY", 2600.0, 2590.0, 2645.0, 0.04, 0.2)

    async def direct(fn, *a, **k):
        return fn(*a, **k)

    def tick(pm, px):
        fake.current_price = px
        asyncio.run(pm.manage_active_positions(db=db_session))
        db_session.refresh(trade)

    with (
        patch.dict("sys.modules", {"MetaTrader5": fake}),
        patch("backend.app.ai_brain.position_manager.mt5_connector.is_connected", True),
        patch("backend.app.ai_brain.position_manager.mt5_actor.run_position", side_effect=direct),
        patch("backend.app.ai_brain.position_manager.manager.broadcast", new_callable=AsyncMock),
        patch("backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_breakeven_locked", new_callable=AsyncMock),
    ):
        pm = PositionManager()
        tick(pm, 2609.0)
        assert fake.sl == 2590.0 and trade.targets_hit == 0
        tick(pm, 2616.0)
        assert fake.lots == pytest.approx(0.03) and trade.targets_hit == 1 and fake.sl > 2600.0
        tick(pm, 2616.0)
        assert fake.lots == pytest.approx(0.03)
        pm = PositionManager()  # restart: progress comes back from the database
        tick(pm, 2626.0)
        assert fake.lots == pytest.approx(0.02) and trade.targets_hit == 2 and fake.sl == 2615.0
        tick(pm, 2618.0)
        assert fake.sl == 2615.0 and trade.targets_hit == 2
    db_session.delete(trade)
    db_session.commit()


@pytest.mark.parametrize("auto,status", [(True, "DEMO_ACTIVE"), (False, "DEMO_PAUSED")])
def test_wallet_card_keeps_the_backtest_numbers(db_session, auto, status):
    from backend.app.strategy_factory.strategy_wallet import (
        add_passing_strategy_to_wallet,
        add_probation_strategy_to_wallet,
        list_wallet_entries,
    )

    details = {"start_balance_usd": 10000.0, "unseen": {"net_pnl_usd": 240.2, "max_dd_pct": 1.0}}
    common = dict(
        combination_id=None, proposal_id=None, symbol="GOLD#", timeframe="H1", strategy_id="s", name="n", spec_json="{}",
        pf=1.5, expectancy_r=0.2, max_dd_pct=1.0, trades=40, details=details,
    )
    a = add_passing_strategy_to_wallet(db_session, dsl_hash=f"card_{auto}", auto_demo=auto, **common)
    b = add_probation_strategy_to_wallet(db_session, dsl_hash=f"trial_{auto}", **common)
    items = {i["id"]: i for i in list_wallet_entries(db_session)}
    assert items[a.id]["status"] == status and items[a.id]["demo_enabled"] is auto
    assert items[a.id]["backtest"] == items[b.id]["backtest"] == details


def test_account_fit_uses_the_smallest_order(monkeypatch):
    from backend.app.data_layer.bar_store import ParquetBarStore
    from backend.app.strategy_factory import strategy_wallet as sw

    bars = _bars([(2600.0, 2610.0, 2590.0, 2600.0)] * 300)  # ATR = 20
    monkeypatch.setattr(ParquetBarStore, "load_bars", lambda self, *a, **k: bars)
    row = SimpleNamespace(id=1, symbol="GOLD#", timeframe="H1", spec_json='{"sl_rule":{"atr_mult":1.5}}')
    assert sw.estimate_min_lot_risk_usd(row) == pytest.approx(30.0, abs=0.5)  # 0.01 lot x $30 stop


def test_unproven_strategy_keeps_its_trial_label_after_restart(db_session):
    from backend.app.strategy_factory.strategy_wallet import activate_passed_wallet_strategies

    _settings(db_session, "DEMO", True)
    row = _passed_row(db_session, "relabel")
    db_session.add(CombinationLifecycle(combination_id=row.combination_id, status="PROBATION"))
    db_session.commit()
    assert row.id not in activate_passed_wallet_strategies(db_session)
    db_session.refresh(row)
    assert row.status == "PROBATION" and _status(db_session, row) == "PROBATION"


def test_price_only_style_has_no_trend_filter():
    for v in range(br.template_count("PRICE")):
        raw = br.build_template("GOLD#", "H1", "PRICE", v)
        assert raw["htf_filter"] == "NONE" and raw["filters"] == []


def test_retest_rotation_gives_every_market_timeframe_and_style_a_turn(db_session):
    from backend.app.db.models import AIStrategyProposal
    from backend.app.strategy_factory import research_scheduler as rs

    db_session.query(AIStrategyProposal).filter(
        AIStrategyProposal.selection_reason.like("[BREAKOUT_RETEST%")
    ).delete(synchronize_session=False)
    # Markets another test marked as short of history today are skipped by design
    db_session.query(AIStrategyProposal).filter(AIStrategyProposal.status == "INSUFFICIENT_HISTORY").update(
        {"status": "REJECTED"}, synchronize_session=False
    )

    def add(symbol, tf, reason, n):
        db_session.add(
            AIStrategyProposal(
                proposal_hash=f"rot{n}", symbol=symbol, timeframe=tf, setup_type="x", strategy_id="x", spec_json="{}",
                rationale="", selection_reason=reason, status="TESTED", created_by="LLM_NEW_SETUP",
            )
        )
        db_session.commit()

    for n in range(30):  # old, unrelated research on gold
        add("GOLD#", "M5", "[NEW_SETUP 100% budget] x", n)
    seen = set()
    for n in range(24):
        sym, _, tf, _, _ = rs.select_next_research_target(
            db_session, pairs=["GOLD#", "SILVER#", "OILCASH#"], setups=["liquidity_sweep_fvg_v1"],
            timeframes=["M15", "H1"], cycle_mode="NEW_SETUP", retest_focus=True,
        )
        style = rs._next_retest_style(db_session, sym, tf)
        seen.add((sym.upper(), tf, style))
        add(sym, tf, f"[BREAKOUT_RETEST · {style}] x", 100 + n)
    assert len(seen) == 3 * 2 * 4


def test_lab_signal_becomes_a_recorded_demo_trade(db_session):
    """Trial strategy signal -> real gate chain -> real order code -> trade row that names the strategy (fake broker)."""
    import asyncio
    from datetime import datetime, timezone
    from decimal import Decimal
    from unittest.mock import MagicMock, patch

    from backend.app.api.routes.trades import trade_opened_by
    from backend.app.db.models import TradeLedger
    from backend.app.mt5_bridge.connector import mt5_connector
    from backend.app.mt5_bridge.mt5_actor import mt5_actor
    from backend.app.strategy_factory.promotion_manager import promotion_manager

    row = _passed_row(db_session, "fulltrade")
    row.status = "PROBATION"
    db_session.add(CombinationLifecycle(combination_id=row.combination_id, status="PROBATION"))
    _settings(db_session, "DEMO", True)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    before = (st.execution_mode, st.max_dollar_risk_per_trade)
    st.execution_mode, st.max_dollar_risk_per_trade = "AUTO", Decimal("50")
    db_session.commit()

    fake, sent = MagicMock(), []
    fake.symbol_info.return_value = SimpleNamespace(
        name="GOLD#", visible=True, digits=2, filling_mode=2, trade_contract_size=100.0, trade_tick_size=0.01,
        trade_tick_value=1.0, volume_min=0.01, volume_max=100.0, volume_step=0.01, point=0.01, spread=18,
    )
    fake.symbol_info_tick.return_value = SimpleNamespace(ask=2650.10, bid=2649.92, time=1_800_000_000)
    fake.account_info.return_value = SimpleNamespace(equity=10000.0, balance=10000.0)
    fake.positions_get.return_value = ()
    fake.orders_get.return_value = ()

    def send(req):
        sent.append(req)
        return SimpleNamespace(retcode=10009, order=990077, deal=1, price=req["price"], volume=req["volume"], comment="OK")

    fake.order_send.side_effect = send

    async def direct(fn, *a, **k):
        return fn(*a, **k)

    try:
        with (
            patch.dict("sys.modules", {"MetaTrader5": fake}),
            patch.object(mt5_connector, "is_connected", True),
            patch.object(mt5_actor, "run_position", side_effect=direct),
        ):
            blocked, neutral, out = (
                asyncio.run(
                    promotion_manager.dispatch_combination_signal(
                        db_session, combination_id=row.combination_id, symbol="GOLD#", direction="BUY",
                        entry_price=2650.10, sl=2640.10, tp1=2665.10, tp2=2690.10, mode="SCALP", spread_points=18,
                        htf_bias_consensus=bias, m15_atr_14=5.0, targets=[2665.10, 2690.10], signal_tf="M15",
                        now_dt=datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc),
                    )
                )
                for bias in ("BEARISH", "NEUTRAL", "BULLISH")
            )
        # The counter-trend gate still blocks against the trend and without one; it only lets the matching trend through
        assert blocked["status"] == neutral["status"] == "BLOCKED_HTF_COUNTER_TREND"
        assert out["dispatched"] is True, out
        assert len(sent) == 1 and sent[0]["volume"] == 0.01 and sent[0]["sl"] == 2640.10 and sent[0]["tp"] == 2690.10
        trade = db_session.query(TradeLedger).filter_by(position_id=990077).one()
        assert (trade.status, trade.combination_id, trade.signal_source) == (
            "OPEN", row.combination_id, "FACTORY_PROBATION",
        )
        assert trade_opened_by(trade, {row.combination_id: row.name}) == {"kind": "AI_LAB", "label": "AI Lab: t"}
    finally:
        db_session.query(TradeLedger).filter_by(position_id=990077).delete()
        st.execution_mode, st.max_dollar_risk_per_trade = before
        db_session.commit()


@pytest.mark.parametrize(
    "source,mode,kind",
    [
        ("M1_TRIGGER_PLAN", "SWING", "AI_SCAN"), ("GEMINI_PLAN", "SCALP", "AI_SCAN"),
        ("SANDBOX_STRATEGY", "SWING", "SAVED_STRATEGY"), ("MANUAL_PORTAL", "SCALP", "MANUAL"),
        (None, "MANUAL", "MANUAL"), (None, "SCALP", "UNKNOWN"),
    ],
)
def test_trade_opener_labels(source, mode, kind):
    from backend.app.api.routes.trades import trade_opened_by

    assert trade_opened_by(SimpleNamespace(signal_source=source, combination_id=None, mode=mode))["kind"] == kind


def test_research_keeps_moving_when_the_ai_is_unreachable(db_session):
    """An AI outage costs one cycle, then built-in strategies are proposed and the back-off stays in place."""
    from unittest.mock import patch

    from backend.app.strategy_factory.research_scheduler import AIResearchScheduler, get_or_create_research_config
    from backend.app.strategy_factory.strategy_generator import LLMProposalError, StrategyGenerator

    cfg = get_or_create_research_config(db_session)
    before = (cfg.research_focus, cfg.enabled_pairs_json, cfg.timeframes_json)
    cfg.research_focus, cfg.enabled_pairs_json, cfg.timeframes_json = "BREAKOUT_RETEST", '["AUDUSD#", "USDCAD#"]', '["H1"]'
    cfg.llm_backoff_until_utc, cfg.llm_consecutive_failures = None, 0
    db_session.commit()
    gen = StrategyGenerator(use_llm=True)
    calls = []

    def down(*a, **k):
        calls.append(1)
        raise LLMProposalError("LLM_SSL_ERROR", "certificate not trusted", model_id="m")

    try:
        with (
            patch.object(gen, "_call_llm", side_effect=down),
            patch(
                "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
                return_value=(True, None, {"span_days": 800.0}, "mock", None),
            ),
        ):
            sched = AIResearchScheduler(generator=gen)
            first = sched.run_single_cycle(db_session, force_execute=False)
            rest = [sched.run_single_cycle(db_session, force_execute=False) for _ in range(2)]
        assert first["status"] == "LLM_ERROR" and len(calls) == 1
        assert [r["status"] for r in rest] == ["QUEUED_FOR_REVIEW"] * 2, rest
        assert {r["symbol"] for r in rest} == {"AUDUSD#", "USDCAD#"}
        db_session.refresh(cfg)
        assert cfg.llm_backoff_until_utc is not None and cfg.llm_consecutive_failures == 1
    finally:
        cfg.research_focus, cfg.enabled_pairs_json, cfg.timeframes_json = before
        cfg.llm_backoff_until_utc, cfg.llm_consecutive_failures, cfg.llm_last_error = None, 0, None
        db_session.commit()


def test_broker_link_loss_is_reported_once_and_cleared():
    from datetime import datetime, timezone

    from backend.app.core.watchdog import WatchdogService

    wd, t0 = WatchdogService(), datetime(2026, 12, 23, tzinfo=timezone.utc)
    at = lambda s: t0 + timedelta(seconds=s)  # noqa: E731
    assert wd.track_broker_link(False, False, t0) is None and wd.broker_link_ok  # app never connected
    assert wd.track_broker_link(False, True, t0) is None and not wd.broker_link_ok
    assert wd.track_broker_link(True, True, at(30)) is None and wd.broker_link_ok  # a short drop raises no alert
    wd.track_broker_link(False, True, at(60))
    assert wd.track_broker_link(False, True, at(181)) == "LOST"
    assert wd.track_broker_link(False, True, at(300)) is None and not wd.broker_link_ok
    assert wd.track_broker_link(True, True, at(400)) == "RESTORED"


@pytest.mark.asyncio
async def test_broker_link_report_is_stored(db_session, monkeypatch):
    from unittest.mock import AsyncMock, patch

    from backend.app.core.watchdog import WatchdogService
    from backend.app.db.models import SystemHealthEvent

    monkeypatch.setattr("backend.app.db.session.SessionLocal", lambda: db_session)
    wd, now = WatchdogService(), now_utc()
    wd.broker_lost_since_utc, wd._broker_loss_reported = now - timedelta(minutes=5), True
    with patch(
        "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_system_guardrail", new_callable=AsyncMock
    ) as send:
        await wd.report_broker_link("LOST", now)
        await wd.report_broker_link("RESTORED", now)
    assert send.await_count == 2 and wd.broker_link_ok
    assert db_session.query(SystemHealthEvent).filter_by(component="BROKER_LINK").count() >= 2


def test_pair_scan_state_names_the_reason(monkeypatch):
    from backend.app.api.routes.ai_brain import pair_scan_state

    def state(sym, on=True, scalp=True, swing=True):
        return pair_scan_state(SimpleNamespace(symbol=sym, enabled=on, scalp_enabled=scalp, swing_enabled=swing))

    assert state("GOLD#") == {"can_scan": True, "scan_note": None}
    assert not state("GOLD#", on=False)["can_scan"]
    assert "both" in state("ETHUSD#", scalp=False, swing=False)["scan_note"]
    assert state("BRENTCash#")["can_scan"]
    from backend.app.core.instruments import SESSION_COMPATIBILITY_MATRIX

    monkeypatch.setitem(SESSION_COMPATIBILITY_MATRIX, "BRENTCash#", {"allowed_windows_utc": [], "disabled": True})
    assert "rule" in state("BRENTCash#")["scan_note"]
