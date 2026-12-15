"""Phase 2 (Module A: Data Layer) Acceptance Tests for AIBrain V5.

Covers every requirement in Build Plan Sections 3 & 10:
  1. Year-partitioned Parquet historical bar store (M1..D1, canonical 11 columns, true UTC, dedup merge).
  2. 3-year chunked MT5 backfill strictly via mt5_actor + UTC conversion + persisted DataQualityReport.
  3. Data quality checks (gaps, duplicates, high < max(O,C), non-positive prices, spread outliers)
     and mandatory backtester refusal when data fails the quality report.
  4. Time-of-day spread & symbol commission/swap cost history wired into XMFeeEngine.
  5. Historical Tier-1 news storage and blackout parity.
  6. Shared leak-free `compute_features(bars_by_tf, as_of_time)` with strict look-ahead proof test.
  7. Feature store & `/api/data/*` endpoint integration.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.learning.feature_store import record_from_computed_features
from backend.app.ai_brain.news_guard import news_guard
from backend.app.api.server import create_app
from backend.app.core.auth import ensure_api_auth_token
from backend.app.data_layer.bar_store import (
    BAR_COLUMNS,
    SUPPORTED_TIMEFRAMES,
    ParquetBarStore,
)
from backend.app.data_layer.cost_history import CostHistoryService, cost_history_service
from backend.app.data_layer.data_quality import generate_data_quality_report
from backend.app.data_layer.feature_pipeline import compute_features, slice_closed_bars_as_of
from backend.app.db.models import DataQualityReport, MacroNewsEvent, SpreadCostProfile, SymbolCostSpec, TradeFeature
from backend.app.db.session import get_db
from backend.app.mt5_bridge.mt5_actor import mt5_actor
from backend.app.strategy_lab.backtester import StrategyBacktester
from backend.app.strategy_lab.xm_fee_model import XMFeeEngine


def _make_clean_ohlcv(
    start_utc: str = "2025-01-06 00:00:00",
    periods: int = 120,
    freq: str = "15min",
    base_price: float = 2650.0,
    spread_pts: int = 18,
    drift: float = 0.05,
) -> pd.DataFrame:
    """Test-only deterministic OHLCV builder (strictly inside backend/tests/)."""
    times = pd.date_range(start=start_utc, periods=periods, freq=freq, tz="UTC")
    idx = np.arange(periods, dtype=float)
    closes = base_price + drift * idx + np.sin(idx * 0.25) * 1.8
    opens = np.concatenate([[base_price], closes[:-1]])
    highs = np.maximum(opens, closes) + 0.65
    lows = np.minimum(opens, closes) - 0.65
    return pd.DataFrame({
        "time": times,
        "open": np.round(opens, 4),
        "high": np.round(highs, 4),
        "low": np.round(lows, 4),
        "close": np.round(closes, 4),
        "tick_volume": np.full(periods, 150, dtype=int),
        "spread": np.full(periods, spread_pts, dtype=int),
    })


# ---------------------------------------------------------------------------
# 1. Parquet Bar Store: year partitioning, canonical schema, UTC & dedup merge
# ---------------------------------------------------------------------------
def test_parquet_bar_store_partitioning_schema_and_dedup(tmp_path):
    store = ParquetBarStore(base_dir=tmp_path)
    df_2024 = _make_clean_ohlcv("2024-12-30 00:00:00", periods=40, freq="1h", base_price=2600.0)
    df_2025 = _make_clean_ohlcv("2025-01-01 00:00:00", periods=40, freq="1h", base_price=2620.0)
    combined = pd.concat([df_2024, df_2025], ignore_index=True)

    meta = store.save_bars("GOLD#", "H1", combined, source="MT5_BROKER")
    assert meta["rows_written"] == 80
    assert len(meta["files"]) == 2  # 2024.parquet and 2025.parquet

    # Verify exact year partition paths exist
    assert (tmp_path / "GOLD_HASH" / "H1" / "2024.parquet").exists()
    assert (tmp_path / "GOLD_HASH" / "H1" / "2025.parquet").exists()

    # Re-saving overlapping slice deduplicates cleanly
    store.save_bars("GOLD#", "H1", df_2025.iloc[:10], source="MT5_BROKER")
    loaded = store.load_bars("GOLD#", "H1")
    assert list(loaded.columns) == list(BAR_COLUMNS)
    assert len(loaded) == 80
    assert str(loaded["time_utc"].dt.tz) == "UTC"
    assert loaded["time_utc"].is_monotonic_increasing

    # UTC date-range slice
    sliced = store.load_bars("GOLD#", "H1", start_utc="2025-01-01T00:00:00Z", end_utc="2025-01-01T12:00:00Z", as_ohlcv_compat=True)
    assert len(sliced) == 13
    assert "time" in sliced.columns and "spread" in sliced.columns

    inv = store.list_inventory()
    assert len(inv) == 1
    assert inv[0]["symbol"] == "GOLD#"
    assert inv[0]["timeframe"] == "H1"
    assert inv[0]["years"] == ["2024", "2025"]
    assert inv[0]["bars_count"] == 80
    assert set(SUPPORTED_TIMEFRAMES) == {"M1", "M5", "M15", "M30", "H1", "H2", "H4", "D1"}


# ---------------------------------------------------------------------------
# 2. 3-Year Chunked MT5 Backfill via mt5_actor (true UTC + quality + cost)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_mt5_3year_chunked_backfill_via_actor_in_utc(tmp_path, db_session):
    store = ParquetBarStore(base_dir=tmp_path)
    actor_thread_flags = []
    chunk_calls = []

    broker_offset_sec = 7200  # GMT+2

    fake = MagicMock()
    fake.terminal_info.return_value = SimpleNamespace(connected=True)
    fake.symbol_select.return_value = True
    fake.symbol_info.return_value = SimpleNamespace(
        swap_long=-12.5,
        swap_short=4.2,
        swap_rollover3days=3,
        trade_contract_size=100.0,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        digits=2,
        visible=True,
    )

    def _copy_rates_range(sym, tf_const, b_from, b_to):
        actor_thread_flags.append(mt5_actor.is_on_actor_thread())
        chunk_calls.append((b_from, b_to))
        # Generate 5 clean H1 bars inside this chunk in BROKER SERVER EPOCH (UTC + 7200)
        start_utc_dt = b_from.replace(tzinfo=timezone.utc) - timedelta(seconds=broker_offset_sec)
        rows = []
        for k in range(5):
            true_utc = start_utc_dt + timedelta(hours=k)
            broker_epoch = int(true_utc.timestamp()) + broker_offset_sec
            base = 2600.0 + k * 0.5
            rows.append({
                "time": broker_epoch,
                "open": base,
                "high": base + 1.0,
                "low": base - 1.0,
                "close": base + 0.4,
                "tick_volume": 200,
                "spread": 20 if true_utc.hour < 8 else 14,
            })
        return rows

    fake.copy_rates_range.side_effect = _copy_rates_range

    end_ref = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    with patch.dict("sys.modules", {"MetaTrader5": fake}), \
         patch("backend.app.data_layer.bar_store.get_bar_time_offset_sec", return_value=broker_offset_sec):
        res = await store.backfill_from_mt5(
            symbol="GOLD#",
            timeframes=["H1"],
            years=3.0,
            end_utc=end_ref,
            db=db_session,
            record_costs=True,
            run_quality_report=True,
        )

    assert len(chunk_calls) >= 3  # 3 years split into >=3 yearly chunks for H1
    assert all(actor_thread_flags), "Every copy_rates_range call must execute on MT5Worker actor thread!"
    assert res["broker_offset_sec"] == 7200
    assert res["timeframes"]["H1"]["bars_stored"] >= 15

    # Verify stored timestamps were converted from broker server time back to true UTC
    loaded = store.load_bars("GOLD#", "H1")
    first_chunk_utc = chunk_calls[0][0].replace(tzinfo=timezone.utc) - timedelta(seconds=broker_offset_sec)
    assert loaded["time_utc"].iloc[0].to_pydatetime() == first_chunk_utc

    # Verify DataQualityReport & SymbolCostSpec were persisted
    qr_row = db_session.query(DataQualityReport).filter_by(symbol="GOLD#", timeframe="H1").order_by(DataQualityReport.id.desc()).first()
    assert qr_row is not None
    spec_row = db_session.query(SymbolCostSpec).filter_by(symbol="GOLD#").first()
    assert spec_row is not None
    assert float(spec_row.swap_long) == pytest.approx(-12.5)


# ---------------------------------------------------------------------------
# 3. Data Quality Report catches every anomaly & backtester refuses failed data
# ---------------------------------------------------------------------------
def test_data_quality_report_rejects_anomalies_and_gates_backtester(db_session):
    clean = _make_clean_ohlcv("2025-02-03 00:00:00", periods=80, freq="15min")
    qr_ok = generate_data_quality_report(clean, "GOLD#", "M15", db=db_session, persist=True)
    assert qr_ok.passed is True
    assert qr_ok.report_id is not None
    assert len(qr_ok.data_hash) == 64

    # (a) Duplicate timestamp
    dup_df = pd.concat([clean.iloc[:20], clean.iloc[19:20], clean.iloc[20:]], ignore_index=True)
    qr_dup = generate_data_quality_report(dup_df, "GOLD#", "M15")
    assert qr_dup.passed is False and qr_dup.duplicate_count >= 1

    # (b) OHLC anomaly: high < max(open, close)
    bad_ohlc = clean.copy()
    bad_ohlc.loc[10, "high"] = bad_ohlc.loc[10, "close"] - 5.0
    qr_ohlc = generate_data_quality_report(bad_ohlc, "GOLD#", "M15")
    assert qr_ohlc.passed is False and qr_ohlc.ohlc_anomaly_count >= 1

    # (c) Zero/negative price
    neg_df = clean.copy()
    neg_df.loc[5, "low"] = -1.0
    qr_neg = generate_data_quality_report(neg_df, "GOLD#", "M15")
    assert qr_neg.passed is False and qr_neg.non_positive_count >= 1

    # (d) Abnormal gap outside market hours (> 72h for non-crypto)
    gap_df = clean.copy()
    gap_df.loc[40:, "time"] = gap_df.loc[40:, "time"] + pd.Timedelta(days=10)
    qr_gap = generate_data_quality_report(gap_df, "GOLD#", "M15")
    assert qr_gap.passed is False and qr_gap.gap_count >= 1

    # (e) Negative spread & extreme spread outlier
    bad_sp = clean.copy()
    bad_sp.loc[12, "spread"] = -5
    qr_sp_neg = generate_data_quality_report(bad_sp, "GOLD#", "M15")
    assert qr_sp_neg.passed is False and qr_sp_neg.spread_outlier_count >= 1

    ext_sp = clean.copy()
    ext_sp.loc[15, "spread"] = 5000  # extreme spike > 20x max_spread
    qr_sp_ext = generate_data_quality_report(ext_sp, "GOLD#", "M15")
    assert qr_sp_ext.passed is False and qr_sp_ext.spread_outlier_count >= 1

    # Mandatory backtester refusal on ANY failed dataset
    bt = StrategyBacktester(session=db_session)
    dummy_strat = "DEFAULT_PARAMS = {}\ndef evaluate(df, params):\n    return None\n"
    for bad_data in (dup_df, bad_ohlc, neg_df, gap_df, bad_sp, ext_sp):
        with pytest.raises(ValueError, match="data quality report"):
            bt.run_backtest(
                strategy_code=dummy_strat,
                symbol="GOLD#",
                df=bad_data,
                timeframe="M15",
                save_to_db=False,
                strict_data_validation=True,
            )

    # Clean dataset succeeds and returns embedded data_quality_report
    res_ok = bt.run_backtest(
        strategy_code=dummy_strat,
        symbol="GOLD#",
        df=clean,
        timeframe="M15",
        save_to_db=False,
        strict_data_validation=True,
    )
    assert res_ok["data_quality_report"]["passed"] is True
    assert res_ok["data_quality_report"]["bars_count"] == 80


# ---------------------------------------------------------------------------
# 4. Time-of-Day Spread & Cost History wired into XMFeeEngine
# ---------------------------------------------------------------------------
def test_tod_spread_and_commission_used_by_fee_engine(db_session):
    cost_history_service.clear_cache()

    # Record wider Asia spread (02:00 UTC = 36 pts) vs tight London/NY overlap (14:00 UTC = 12 pts)
    t_asia = datetime(2025, 3, 5, 2, 15, tzinfo=timezone.utc)
    t_ldn_ny = datetime(2025, 3, 5, 14, 15, tzinfo=timezone.utc)
    for _ in range(5):
        cost_history_service.record_live_spread_tick(db_session, "GOLD#", 36.0, timestamp_utc=t_asia)
        cost_history_service.record_live_spread_tick(db_session, "GOLD#", 12.0, timestamp_utc=t_ldn_ny)

    cost_history_service.upsert_symbol_cost_spec(
        db_session,
        symbol="GOLD#",
        commission_per_lot_usd=7.0,
        swap_long=-10.0,
        swap_short=3.0,
        three_day_swap_day=2,
    )

    fee_eng = XMFeeEngine(session=db_session)
    f_asia = fee_eng.calculate_trade_friction(
        symbol="GOLD#",
        direction="BUY",
        lots=0.10,
        entry_price=2650.0,
        exit_price=2660.0,
        entry_time=t_asia,
        exit_time=t_asia + timedelta(minutes=30),
        bar_spread_points=0,  # forces ToD spread lookup!
    )
    f_ldn = fee_eng.calculate_trade_friction(
        symbol="GOLD#",
        direction="BUY",
        lots=0.10,
        entry_price=2650.0,
        exit_price=2660.0,
        entry_time=t_ldn_ny,
        exit_time=t_ldn_ny + timedelta(minutes=30),
        bar_spread_points=0,
    )

    assert f_asia["spread_points"] == pytest.approx(36.0)
    assert f_ldn["spread_points"] == pytest.approx(12.0)
    assert f_asia["spread_cost"] > f_ldn["spread_cost"]
    assert f_asia["commission"] == pytest.approx(0.70)  # $7/lot * 0.10 lots


# ---------------------------------------------------------------------------
# 5. Historical Tier-1 News Blackout Parity
# ---------------------------------------------------------------------------
def test_historical_news_storage_and_blackout_parity(db_session):
    ev_t = datetime(2025, 5, 7, 18, 0, tzinfo=timezone.utc)
    db_session.query(MacroNewsEvent).filter(
        MacroNewsEvent.event_time_utc == ev_t,
        MacroNewsEvent.title == "FOMC Historical Parity Test",
    ).delete(synchronize_session=False)
    db_session.commit()

    inserted = news_guard.ingest_historical_events(
        db_session,
        [{"event_time_utc": ev_t.isoformat(), "currency": "USD", "title": "FOMC Historical Parity Test", "impact": "HIGH"}],
    )
    assert inserted == 1
    # Re-ingesting exact same event is idempotent
    assert news_guard.ingest_historical_events(
        db_session,
        [{"event_time_utc": ev_t.isoformat(), "currency": "USD", "title": "FOMC Historical Parity Test", "impact": "HIGH"}],
    ) == 0

    hist = news_guard.load_historical_events(
        db_session,
        start_utc=ev_t - timedelta(hours=2),
        end_utc=ev_t + timedelta(hours=2),
        symbol="GOLD#",
    )
    assert any(e["title"] == "FOMC Historical Parity Test" for e in hist)

    df_m15 = _make_clean_ohlcv("2025-05-06 00:00:00", periods=200, freq="15min")
    # 10 minutes before FOMC -> inside blackout
    f_in = compute_features({"M15": df_m15}, as_of_time=ev_t - timedelta(minutes=10), symbol="GOLD#", historical_news=hist)
    assert f_in["in_news_blackout"] is True
    assert f_in["minutes_to_news"] == pytest.approx(10.0)

    # 30 minutes after FOMC -> outside blackout
    f_out = compute_features({"M15": df_m15}, as_of_time=ev_t + timedelta(minutes=30), symbol="GOLD#", historical_news=hist)
    assert f_out["in_news_blackout"] is False
    assert f_out["minutes_since_news"] == pytest.approx(30.0)


# ---------------------------------------------------------------------------
# 6. STRICT LOOK-AHEAD PROOF TEST for shared compute_features(bars, as_of_time)
# ---------------------------------------------------------------------------
def test_compute_features_strict_zero_lookahead_and_all_required_fields():
    """Section 1.7 & 10: Truncated bars at T vs full bars with forming+future spikes produce IDENTICAL features."""
    m15_full = _make_clean_ohlcv("2025-01-06 00:00:00", periods=450, freq="15min", base_price=2650.0, drift=0.08)
    h1_full = _make_clean_ohlcv("2025-01-01 00:00:00", periods=260, freq="1h", base_price=2630.0, drift=0.25)
    h2_full = _make_clean_ohlcv("2024-12-28 00:00:00", periods=180, freq="2h", base_price=2610.0, drift=0.40)
    h4_full = _make_clean_ohlcv("2024-12-20 00:00:00", periods=160, freq="4h", base_price=2590.0, drift=0.60)
    d1_full = _make_clean_ohlcv("2024-11-01 00:00:00", periods=90, freq="1D", base_price=2550.0, drift=1.50)

    # Choose T mid-hour (2025-01-09 14:30 UTC):
    # - The H1 bar opened at 14:00 closes at 15:00 -> FORMING at T (must be EXCLUDED!)
    # - The H4 bar opened at 12:00 closes at 16:00 -> FORMING at T (must be EXCLUDED!)
    # - The M15 bar opened at 14:15 closes at 14:30 -> CLOSED at T (included)
    # - The M15 bar opened at 14:30 closes at 14:45 -> FORMING at T (must be EXCLUDED!)
    T = pd.Timestamp("2025-01-09 14:30:00", tz="UTC")

    # Inject massive future spikes into every forming and post-T bar in the full dataset
    def _poison_future(df: pd.DataFrame, tf: str) -> pd.DataFrame:
        out = df.copy()
        closed_only = slice_closed_bars_as_of(out, tf, T)
        last_closed_t = closed_only["time"].iloc[-1]
        future_mask = pd.to_datetime(out["time"], utc=True) > last_closed_t
        assert future_mask.any(), f"Expected forming/future bars to poison for {tf}"
        out.loc[future_mask, "open"] = 9999.0
        out.loc[future_mask, "high"] = 12000.0
        out.loc[future_mask, "low"] = 500.0
        out.loc[future_mask, "close"] = 9500.0
        out.loc[future_mask, "spread"] = 999
        return out

    bars_full_poisoned = {
        "M15": _poison_future(m15_full, "M15"),
        "H1": _poison_future(h1_full, "H1"),
        "H2": _poison_future(h2_full, "H2"),
        "H4": _poison_future(h4_full, "H4"),
        "D1": _poison_future(d1_full, "D1"),
    }
    bars_truncated = {
        tf: slice_closed_bars_as_of(df, tf, T)
        for tf, df in [("M15", m15_full), ("H1", h1_full), ("H2", h2_full), ("H4", h4_full), ("D1", d1_full)]
    }

    news_ev = [{"event_time_utc": datetime(2025, 1, 9, 15, 0, tzinfo=timezone.utc), "currency": "USD", "title": "CPI", "impact": "HIGH"}]

    f_trunc = compute_features(bars_truncated, as_of_time=T, symbol="GOLD#", historical_news=news_ev)
    f_full = compute_features(bars_full_poisoned, as_of_time=T, symbol="GOLD#", historical_news=news_ev)

    assert f_trunc == f_full, f"LOOK-AHEAD LEAKAGE DETECTED! Diff keys: {[k for k in f_trunc if f_trunc[k] != f_full[k]]}"

    # Verify every Section 3.5 feature is populated
    required_keys = {
        "atr_14_by_tf", "m15_atr_14", "adr_used_pct", "htf_bias_consensus",
        "ema_20_slope", "ema_50_slope", "ema_20_dist_atr", "ema_50_dist_atr",
        "rsi_14", "swing_structure", "dist_to_m15_swing_high_atr", "dist_to_m15_swing_low_atr",
        "has_fvg", "liquidity_sweep_flag", "session_tag", "day_of_week",
        "minutes_to_news", "minutes_since_news", "spread_pct_of_sl",
        "volatility_percentile_100", "volatility_regime", "market_regime",
    }
    assert required_keys.issubset(set(f_trunc.keys()))
    assert f_trunc["last_close"] < 4000.0  # never saw poisoned 9500.0 close
    assert f_trunc["minutes_to_news"] == pytest.approx(30.0)
    assert f_trunc["volatility_regime"] in ("LOW", "NORMAL", "HIGH")
    assert f_trunc["market_regime"] in ("TREND", "RANGE")


# ---------------------------------------------------------------------------
# 7. Feature Store integration + /api/data/* routes
# ---------------------------------------------------------------------------
def test_feature_store_adapter_and_data_api_routes(db_session):
    df_m15 = _make_clean_ohlcv("2025-04-07 08:00:00", periods=120, freq="15min")
    as_of = pd.Timestamp("2025-04-08 12:00:00", tz="UTC")
    feats = compute_features({"M15": df_m15}, as_of_time=as_of, symbol="GOLD#", historical_news=[])

    tf_row = record_from_computed_features(
        db_session,
        feats,
        mode="SCALP",
        direction="BUY",
        source="BACKTEST",
        status="TAKEN",
        entry_price=feats["last_close"],
        sl=feats["last_close"] - 5.0,
        tp1=feats["last_close"] + 8.0,
        tp2=feats["last_close"] + 12.0,
        signal_source="PHASE2_TEST",
    )
    assert tf_row.id is not None
    assert tf_row.symbol == "GOLD#"
    assert tf_row.regime in ("TREND", "RANGE")

    # Verify authenticated /api/data/* routes respond cleanly
    app = create_app(enable_lifespan_tasks=False)
    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app)
    token = ensure_api_auth_token()
    headers = {"Authorization": f"Bearer {token}"}

    r_inv = client.get("/api/data/inventory", headers=headers)
    assert r_inv.status_code == 200
    assert "supported_timeframes" in r_inv.json()

    r_qr = client.get("/api/data/quality-reports", headers=headers)
    assert r_qr.status_code == 200

    r_sp = client.get("/api/data/spread-profile/GOLD%23", headers=headers)
    assert r_sp.status_code == 200
    assert "profiles" in r_sp.json()

    # Cleanup
    db_session.delete(tf_row)
    db_session.commit()


# ---------------------------------------------------------------------------
# 8. Partial broker history (e.g. M1/M5 < 3 years) reports actual earliest bar
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_backfill_partial_m1_history_reports_actual_earliest_bar_and_inventory(tmp_path, db_session):
    """Item 2: When MT5 holds < 3y of M1 history, backfill reports actual_earliest_utc & coverage_days cleanly."""
    store = ParquetBarStore(base_dir=tmp_path)
    broker_offset_sec = 7200
    end_ref = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    # Simulate broker only retaining the most recent 60 days of M1 bars
    broker_earliest_utc = end_ref - timedelta(days=60)

    fake = MagicMock()
    fake.terminal_info.return_value = SimpleNamespace(connected=True)
    fake.symbol_select.return_value = True
    fake.symbol_info.return_value = None

    def _copy_rates_range(sym, tf_const, b_from, b_to):
        chunk_start_utc = b_from.replace(tzinfo=timezone.utc) - timedelta(seconds=broker_offset_sec)
        chunk_end_utc = b_to.replace(tzinfo=timezone.utc) - timedelta(seconds=broker_offset_sec)
        if chunk_end_utc <= broker_earliest_utc:
            return None  # Older chunks have no M1 history on broker
        bar_start = max(chunk_start_utc, broker_earliest_utc)
        rows = []
        for k in range(3):
            t = bar_start + timedelta(minutes=k)
            rows.append({
                "time": int(t.timestamp()) + broker_offset_sec,
                "open": 2650.0,
                "high": 2650.8,
                "low": 2649.5,
                "close": 2650.3,
                "tick_volume": 50,
                "spread": 18,
            })
        return rows

    fake.copy_rates_range.side_effect = _copy_rates_range

    with patch.dict("sys.modules", {"MetaTrader5": fake}), \
         patch("backend.app.data_layer.bar_store.get_bar_time_offset_sec", return_value=broker_offset_sec):
        res = await store.backfill_from_mt5(
            symbol="GOLD#",
            timeframes=["M1"],
            years=3.0,
            end_utc=end_ref,
            db=db_session,
            record_costs=False,
            run_quality_report=False,
        )

    m1_res = res["timeframes"]["M1"]
    assert m1_res["bars_stored"] > 0
    assert m1_res["partial_history"] is True
    assert m1_res["actual_earliest_utc"] == broker_earliest_utc.isoformat()
    assert m1_res["coverage_days"] > 0 and m1_res["coverage_days"] < 70
    assert m1_res["partial_history_notice"] is not None

    inv = store.list_inventory()
    assert len(inv) == 1
    assert inv[0]["earliest_bar_utc"] == broker_earliest_utc.isoformat()
    assert inv[0]["latest_bar_utc"] is not None
    assert inv[0]["coverage_days"] == pytest.approx(m1_res["coverage_days"])
