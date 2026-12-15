"""Comprehensive Verification Suite for:
1. 4-Tier High-Water Mark (HWM) Profit Ratchet (+0.60R BE -> +0.80R locks +0.45R -> +1.00R locks +0.65R)
2. Anti-Clipping Protection (AUTO_RULE_EXIT forbidden below +1.00R without NEWS or HTF BOS)
3. Live Market Position Monitor (Adverse BOS cut at -0.55R & REVERSAL_PROTECT_EXIT at +0.70R)
4. Cross-Currency Conflict Lock (GBPUSD# BUY blocks GBPJPY# SELL with BLOCK_CURRENCY_CONFLICT)
5. BRENTCash# DB disabled sync & GOLD# dual H4+H1 EMA50 directional lock
"""

from decimal import Decimal
import numpy as np
import pandas as pd
import pytest

from backend.app.core.clock_sync import now_utc
from backend.app.ai_brain.position_manager import (
    position_manager,
    compute_hwm_target_sl,
    detect_adverse_bos_momentum,
    detect_profitable_reversal_signal,
)
from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
from backend.app.ai_brain.scheduler import scheduler
from backend.app.ai_brain.swing_structure_engine import evaluate_htf_directional_lock
from backend.app.db.models import TradeLedger, TradingPairBot


def test_hwm_ratchet_tier2_locks_045r_at_082r_peak():
    """1. Trade reaching +0.82R (~$41) ratchets SL to +0.45R (~$22.50), preventing $1 or -$50 giveback."""
    # Entry 1.10000, Initial SL 1.09000 (risk = 0.01000 = $50)
    # Peak = +0.82R -> Tier 2 must lock +0.45R = 1.10450
    new_sl, tier_code, label = compute_hwm_target_sl(
        direction="BUY",
        entry_p=1.10000,
        initial_sl=1.09000,
        cur_sl=1.09000,
        peak_r=0.82,
        spread_price=0.00012,
        digits=5,
    )
    assert tier_code == "TIER_2_HWM_45"
    assert label == "+0.45R HWM Floor"
    assert new_sl == pytest.approx(1.10450, abs=1e-5)

    # SELL symmetry: Entry 3600.00, Initial SL 3610.00 (risk = 10.00)
    # Peak = +1.05R -> Tier 3 must lock +0.65R = 3593.50
    sell_sl, sell_tier, sell_label = compute_hwm_target_sl(
        direction="SELL",
        entry_p=3600.00,
        initial_sl=3610.00,
        cur_sl=3610.00,
        peak_r=1.05,
        spread_price=0.30,
        digits=2,
    )
    assert sell_tier == "TIER_3_PRE_TP1_65"
    assert sell_label == "+0.65R Lock"
    assert sell_sl == pytest.approx(3593.50, abs=0.01)


def test_hwm_tier1_breakeven_at_062r_and_no_early_clipping():
    """2. Trade reaching +0.62R (~$31) locks Entry + Spread BE, and AUTO_RULE_EXIT is blocked at +0.30R."""
    be_sl, tier_code, label = compute_hwm_target_sl(
        direction="BUY",
        entry_p=3600.00,
        initial_sl=3590.00,  # SL dist = 10.00
        cur_sl=3590.00,
        peak_r=0.62,
        spread_price=0.30,
        digits=2,
    )
    assert tier_code == "TIER_1_BE"
    assert label == "BE Locked"
    # Entry + (0.30 + 0.05 * 10.00) = 3600.80
    assert be_sl == pytest.approx(3600.80, abs=0.01)

    # Below +0.60R (Tier 0): SL remains untouched
    t0_sl, t0_code, _ = compute_hwm_target_sl(
        direction="BUY",
        entry_p=3600.00,
        initial_sl=3590.00,
        cur_sl=3590.00,
        peak_r=0.45,
        spread_price=0.30,
        digits=2,
    )
    assert t0_code == "TIER_0"
    assert t0_sl is None

    # AUTO_RULE_EXIT strictly blocked at +0.30R
    allowed, reason = position_manager.can_auto_rule_exit(0.30)
    assert allowed is False
    assert "BLOCKED_ANTI_CLIPPING" in reason


@pytest.mark.asyncio
async def test_live_reversal_detects_mss_and_adverse_bos():
    """3. Detects confirmed trigger_tf MSS reversal at +0.70R -> REVERSAL_PROTECT_EXIT, and adverse BOS at -0.60R."""
    n = 30
    times = pd.date_range("2026-12-01", periods=n, freq="5min", tz="UTC")
    # Uptrend into bar 28, then bar 29 breaks prior Higher Low with bearish close & RSI roll-over
    closes = [100.0 + i * 0.4 for i in range(n - 1)] + [105.0]  # sharp MSS break below prior 7-bar low (~108.4)
    opens = [c - 0.2 for c in closes[:-1]] + [111.0]
    highs = [max(o, c) + 0.3 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 0.2 for o, c in zip(opens, closes)]
    vols = [100] * (n - 1) + [220]  # 2.2x volume spike

    df_rev = pd.DataFrame({
        "time": times,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "tick_volume": vols,
    })

    rev = detect_profitable_reversal_signal(
        df_rev, direction="BUY", entry_p=100.0, cur_p=105.0, tp1_p=112.0, exclude_forming=False
    )
    assert rev["triggered"] is True
    assert rev["signal_type"] == "LTF_MSS"

    # Gemini deterministic reversal review at +0.70R should recommend CLOSE_PROFIT_NOW on MSS
    review = await gemini_supervisor.review_open_position_reversal(
        symbol="GOLD#",
        direction="BUY",
        current_r=0.70,
        peak_r=0.85,
        reversal_reason=rev["reason"],
        last_bar_high=rev["bar_high"],
        last_bar_low=rev["bar_low"],
        atr_val=1.5,
        digits=2,
        db=None,
        use_ai=False,
    )
    assert review["decision"] == "CLOSE_PROFIT_NOW"

    # Adverse BOS detection on BUY in drawdown (-0.60R)
    adv = detect_adverse_bos_momentum(df_rev, direction="BUY", exclude_forming=False)
    assert adv["detected"] is True
    assert "Adverse BOS" in adv["reason"]


def test_currency_conflict_lock_brent_disabled_and_gold_dual_htf(db_session):
    """4. GBPUSD# BUY blocks GBPJPY# SELL; BRENTCash# stays disabled; GOLD# SELL blocked if H4 > EMA50."""
    # Clean active trades
    db_session.query(TradeLedger).filter(
        TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING", "PLANNED"])
    ).delete(synchronize_session=False)
    db_session.commit()

    # Open GBPUSD# BUY (Long GBP / Short USD)
    t_gbpusd = TradeLedger(
        account_type="DEMO",
        position_id=777001,
        order_ticket=777001,
        symbol="GBPUSD#",
        magic_number=1001,
        mode="SCALP",
        direction="BUY",
        status="OPEN",
        entry_order_type="MARKET",
        lots=Decimal("0.05"),
        initial_lots=Decimal("0.05"),
        entry_price=Decimal("1.27000"),
        sl=Decimal("1.26500"),
        initial_sl=Decimal("1.26500"),
        tp1=Decimal("1.27750"),
        tp2=Decimal("1.28250"),
        opened_at_utc=now_utc(),
    )
    db_session.add(t_gbpusd)
    db_session.commit()

    # Attempt GBPJPY# SELL (Long JPY / Short GBP) -> MUST be blocked by BLOCK_CURRENCY_CONFLICT
    ok_gbpjpy, msg_gbpjpy = scheduler._check_portfolio_and_correlation_caps("GBPJPY#", "SELL", 0.50, db_session)
    assert ok_gbpjpy is False
    assert "BLOCK_CURRENCY_CONFLICT" in msg_gbpjpy

    # Verify BRENTCash# is disabled in DB after init_db()
    brent = db_session.query(TradingPairBot).filter(TradingPairBot.symbol == "BRENTCash#").first()
    assert brent is not None
    assert brent.enabled is False

    # Verify GOLD# SELL is blocked (NEUTRAL_WAIT) when H1 dips bearish but H4 is above H4_EMA50
    n = 70
    t_h4 = pd.date_range("2026-11-20", periods=n, freq="4h", tz="UTC")
    h4_close = np.linspace(3500.0, 3680.0, n)  # Clearly above H4 EMA50
    df_h4_bull = pd.DataFrame({
        "time": t_h4,
        "open": h4_close - 2.0,
        "high": h4_close + 4.0,
        "low": h4_close - 4.0,
        "close": h4_close,
        "tick_volume": np.full(n, 1000),
    })

    t_h1 = pd.date_range("2026-11-28", periods=n, freq="1h", tz="UTC")
    h1_base = np.linspace(3690.0, 3620.0, n)
    h1_wave = np.sin(np.linspace(0, 6 * np.pi, n)) * 6.0
    h1_close = h1_base + h1_wave
    df_h1_bear = pd.DataFrame({
        "time": t_h1,
        "open": h1_close + 1.5,
        "high": h1_close + 3.0,
        "low": h1_close - 3.0,
        "close": h1_close,
        "tick_volume": np.full(n, 500),
    })

    res_gold = evaluate_htf_directional_lock(
        df_h1_bear, mode="SCALP", df_h4=df_h4_bull, symbol="GOLD#"
    )
    assert res_gold["htf_bias"] == "NEUTRAL_WAIT"
    assert "GOLD# dual HTF block" in res_gold["reason"]

