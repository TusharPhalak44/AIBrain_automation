"""Complete SQLAlchemy 2.0 MySQL Schema Models for xm_trading_v2."""

from datetime import datetime
from decimal import Decimal
from typing import Optional
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from backend.app.db.base import Base
from backend.app.core.clock_sync import now_utc


class AppSettings(Base):
    """Singleton application-wide settings and risk lock thresholds (id=1)."""

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    active_account_type: Mapped[str] = mapped_column(
        String(8), default="DEMO", nullable=False
    )  # DEMO or LIVE
    execution_mode: Mapped[str] = mapped_column(
        String(16), default="MONITOR", nullable=False
    )  # AUTO, COPILOT, MONITOR, HALTED

    # AI Configuration (Gemini — Two-Tier Screen + Decision)
    gemini_api_key_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gemini_live_model: Mapped[str] = mapped_column(
        String(64), default="gemini-3.8-flash", nullable=False
    )
    gemini_forensic_model: Mapped[str] = mapped_column(
        String(64), default="gemini-3.8-flash", nullable=False
    )
    gemini_screen_model: Mapped[str] = mapped_column(
        String(64), default="gemini-3.5-flash", nullable=False
    )
    gemini_screen_api_key_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gemini_decision_model: Mapped[str] = mapped_column(
        String(64), default="gemini-3.8-flash", nullable=False
    )
    gemini_decision_api_key_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gemini_use_same_key: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    radar_daily_token_budget: Mapped[int] = mapped_column(Integer, default=1500000, nullable=False)
    screen_daily_token_budget: Mapped[int] = mapped_column(Integer, default=500000, nullable=False)
    decision_daily_token_budget: Mapped[int] = mapped_column(Integer, default=1000000, nullable=False)
    global_scan_interval_sec: Mapped[int] = mapped_column(Integer, default=300, nullable=False)

    # Hard Risk Locks (Below AI layer — V5 Section 7 defaults, all configurable)
    scalp_risk_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.50"), nullable=False
    )
    swing_risk_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("1.00"), nullable=False
    )
    max_margin_usage_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("15.00"), nullable=False
    )
    daily_dd_limit_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("2.00"), nullable=False
    )
    weekly_dd_limit_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("4.00"), nullable=False
    )
    monthly_dd_limit_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("8.00"), nullable=False
    )
    max_total_open_risk_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("2.00"), nullable=False
    )
    consecutive_loss_pause_hours: Mapped[int] = mapped_column(
        Integer, default=4, nullable=False
    )
    ea_heartbeat_timeout_sec: Mapped[int] = mapped_column(
        Integer, default=120, nullable=False
    )
    live_small_risk_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.10"), nullable=False
    )
    paper_trading_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    max_dollar_risk_per_trade: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=Decimal("50.00"), nullable=False
    )
    micro_account_equity_threshold: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=Decimal("250.00"), nullable=False
    )
    micro_account_max_risk_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("5.00"), nullable=False
    )
    copilot_staging_ttl_min: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    kill_switch_mt5_disconnect_sec: Mapped[int] = mapped_column(Integer, default=120, nullable=False)
    kill_switch_max_consecutive_losses: Mapped[int] = mapped_column(Integer, default=4, nullable=False)

    # Telegram Reporting & Bot
    telegram_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    telegram_bot_token_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    telegram_bot_username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    telegram_admin_chat_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    telegram_thread_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    telegram_notify_pre_trigger: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    telegram_notify_executions: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    telegram_notify_be_and_partials: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    telegram_notify_closures: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    telegram_notify_system_alerts: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    telegram_silent_pre_trigger: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Timezones
    display_timezone: Mapped[str] = mapped_column(
        String(32), default="Asia/Kolkata", nullable=False
    )
    broker_tz_offset_sec: Mapped[int] = mapped_column(
        Integer, default=7200, nullable=False
    )  # Dynamic broker UTC offset (e.g. 7200 = GMT+2)

    # Gemini Usage & Free Tier Switch
    gemini_use_free_tier: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Scanner Timeframe Matrix & Unified MTF Profile (Phase 1.1)
    scalp_planning_tf: Mapped[str] = mapped_column(String(16), default="M15", nullable=False)
    scalp_execution_tf: Mapped[str] = mapped_column(String(16), default="M1", nullable=False)
    swing_planning_tf: Mapped[str] = mapped_column(String(16), default="H4", nullable=False)
    swing_execution_tf: Mapped[str] = mapped_column(String(16), default="M15", nullable=False)
    htf_bias_tfs_json: Mapped[str] = mapped_column(
        String(64), default='["H4","H2","H1"]', nullable=False
    )
    structure_tf: Mapped[str] = mapped_column(String(16), default="M15", nullable=False)
    entry_tf: Mapped[str] = mapped_column(String(16), default="M1", nullable=False)
    m15_tp2_atr_cap_mult: Mapped[Decimal] = mapped_column(
        Numeric(6, 2), default=Decimal("6.00"), nullable=False
    )
    # Phase 4.1: Configurable stop-loss mode per trading style (default M15_STRUCTURE unchanged)
    sl_mode_scalp: Mapped[str] = mapped_column(
        String(24), default="M15_STRUCTURE", nullable=False
    )  # M15_STRUCTURE, M5_ATR, M1_SWEEP
    sl_mode_swing: Mapped[str] = mapped_column(
        String(24), default="M15_STRUCTURE", nullable=False
    )  # M15_STRUCTURE, M5_ATR, M1_SWEEP

    # Phase 2: Strategy Arbiter & Portfolio Overlap Controls
    scalp_swing_policy: Mapped[str] = mapped_column(
        String(32), default="SWING_OWNS_DIRECTION", nullable=False
    )  # SWING_OWNS_DIRECTION, ALLOW_INDEPENDENT, SWING_ONLY
    arbiter_dedupe_bars: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    arbiter_conflict_margin: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.20"), nullable=False
    )
    max_net_currency_exposure: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    max_total_open_risk_r: Mapped[Decimal] = mapped_column(
        Numeric(6, 2), default=Decimal("5.00"), nullable=False
    )
    max_total_open_risk_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=Decimal("250.00"), nullable=False
    )

    # Phase 3: Statistically Honest Learning Engine Controls
    live_edge_gate_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    live_edge_gate_override_until_utc: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    live_edge_gate_override_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    live_edge_gate_override_approved_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    adaptive_risk_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    max_live_rules_per_pair: Mapped[int] = mapped_column(Integer, default=8, nullable=False)
    max_block_rate_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("60.00"), nullable=False
    )
    nightly_learning_hour_utc: Mapped[int] = mapped_column(Integer, default=2, nullable=False)

    # Automated Daily Cache Hygiene
    cache_auto_daily_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    cache_daily_purge_hour_utc: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_daily_purge_minute_utc: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    cache_last_cleared_at_utc: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Remote MySQL Hosting & Backup Hub
    remote_db_host: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    remote_db_port: Mapped[Optional[int]] = mapped_column(Integer, default=3306, nullable=True)
    remote_db_user: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    remote_db_pass_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    remote_db_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    active_db_target: Mapped[str] = mapped_column(
        String(16), default="LOCAL_XAMPP", nullable=False
    )  # LOCAL_XAMPP or REMOTE_HOSTED

    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )



class MT5AccountProfile(Base):
    """MT5 Profile configurations strictly partitioned for DEMO and LIVE accounts."""

    __tablename__ = "mt5_account_profiles"

    account_type: Mapped[str] = mapped_column(
        String(8), primary_key=True
    )  # DEMO or LIVE
    login_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    password_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    server_name: Mapped[str] = mapped_column(
        String(128), default="", nullable=False
    )
    terminal_path: Mapped[str] = mapped_column(
        String(512),
        default=r"C:\Program Files\XM Global MT5\terminal64.exe",
        nullable=False,
    )
    symbol_suffix: Mapped[str] = mapped_column(
        String(16), default="#", nullable=False
    )  # '#' for XM Ultra Low, '' for Standard, 'm#' for Micro
    account_currency: Mapped[str] = mapped_column(
        String(8), default="USD", nullable=False
    )
    leverage: Mapped[int] = mapped_column(Integer, default=1000, nullable=False)
    last_balance: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    last_equity: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    is_connected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )



class TradingPairBot(Base):
    """Trading pair specifications and per-pair bot parameters."""

    __tablename__ = "trading_pair_bots"

    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)  # e.g., GOLD#, EURUSD#, BTCUSD#
    asset_class: Mapped[str] = mapped_column(
        String(16), nullable=False
    )  # METAL, FOREX, CRYPTO
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    scalp_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    swing_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    scan_interval_sec: Mapped[int] = mapped_column(Integer, default=60, nullable=False)

    scalp_strategy_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    swing_strategy_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    risk_pct_scalp: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.50"), nullable=False
    )
    risk_pct_swing: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("1.00"), nullable=False
    )
    max_spread_points: Mapped[int] = mapped_column(Integer, default=35, nullable=False)

    # Broker Instrument Specs (populated from MT5 symbol_info)
    contract_size: Mapped[Decimal] = mapped_column(
        Numeric(18, 4), default=Decimal("100.0000"), nullable=False
    )
    tick_size: Mapped[Decimal] = mapped_column(
        Numeric(18, 6), default=Decimal("0.010000"), nullable=False
    )
    tick_value: Mapped[Decimal] = mapped_column(
        Numeric(18, 6), default=Decimal("1.000000"), nullable=False
    )
    digits: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    stops_level: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    volume_min: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), default=Decimal("0.0100"), nullable=False
    )
    volume_step: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), default=Decimal("0.0100"), nullable=False
    )
    swap_long: Mapped[Decimal] = mapped_column(
        Numeric(14, 4), default=Decimal("0.0000"), nullable=False
    )
    swap_short: Mapped[Decimal] = mapped_column(
        Numeric(14, 4), default=Decimal("0.0000"), nullable=False
    )
    three_day_swap_day: Mapped[int] = mapped_column(
        Integer, default=3, nullable=False
    )  # 3 = Wednesday
    ea_last_heartbeat_utc: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class StrategyScript(Base):
    """User-defined or built-in Python Strategy Sandbox scripts."""

    __tablename__ = "strategy_scripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    target_mode: Mapped[str] = mapped_column(
        String(16), default="BOTH", nullable=False
    )  # SCALP, SWING, BOTH
    python_code: Mapped[str] = mapped_column(Text, nullable=False)
    default_params_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class BacktestRun(Base):
    """Backtesting results with realistic fee and slippage accounting."""

    __tablename__ = "backtest_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    test_mode: Mapped[str] = mapped_column(
        String(32), default="ACCOUNT_100", nullable=False
    )  # ACCOUNT_100, PER_TRADE_100
    capital_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("100.00"), nullable=False
    )
    total_trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    win_rate_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.00"), nullable=False
    )
    gross_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    spread_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    swap_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    commission_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    net_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    net_roi_pct: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    max_dd_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.00"), nullable=False
    )
    profit_factor: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    is_saved_bookmark: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    custom_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    strategy_code_snapshot: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    params_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    trades_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Phase 3 Unified Backtesting Engine metadata
    combine_mode: Mapped[str] = mapped_column(String(32), default="STRATEGY_ONLY", nullable=False)
    replay_mode_label: Mapped[str] = mapped_column(String(32), default="deterministic", nullable=False)
    data_start_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    data_end_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    code_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    gate_settings_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_rejections_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_oos_summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class SavedStrategy(Base):
    """
    Saved Strategies and Empirical PnL Vault.
    Stores proven strategies with empirical scorecard metrics.
    """

    __tablename__ = "saved_strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_code: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)  # SCALP, SWING, BOTH
    planning_tf: Mapped[str] = mapped_column(String(16), default="M15", nullable=False)
    execution_tf: Mapped[str] = mapped_column(String(16), default="M5", nullable=False)
    symbols_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)  # e.g. ["EURUSD#", "GOLD#"]
    rules_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    prompt_template: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Empirical Scorecard Metrics
    tested_net_pnl: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    profit_factor: Mapped[Decimal] = mapped_column(
        Numeric(6, 2), default=Decimal("1.00"), nullable=False
    )
    win_rate_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("50.00"), nullable=False
    )
    total_r: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    max_drawdown_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.00"), nullable=False
    )
    sample_trades_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    test_source: Mapped[str] = mapped_column(
        String(32), default="BACKTEST_XM", nullable=False
    )  # BACKTEST_XM, LIVE_VERIFIED
    tested_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    is_active_live: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    combination_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )



class TradeLedger(Base):
    """Central ledger for all planned, open, and closed positions."""

    __tablename__ = "trade_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_type: Mapped[str] = mapped_column(
        String(8), default="DEMO", nullable=False, index=True
    )  # DEMO or LIVE
    position_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, index=True
    )  # MT5 Position ID
    order_ticket: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    magic_number: Mapped[int] = mapped_column(
        Integer, default=1001, nullable=False, index=True
    )  # 1001 = SCALP, 2001 = SWING, 0 = MANUAL
    mode: Mapped[str] = mapped_column(
        String(16), default="SCALP", nullable=False
    )  # SCALP, SWING, MANUAL
    direction: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY or SELL
    status: Mapped[str] = mapped_column(
        String(16), default="OPEN", nullable=False, index=True
    )  # PLANNED, PENDING, OPEN, PARTIAL_TP1, CLOSED

    lots: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), nullable=False
    )  # Current remaining lots
    initial_lots: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), nullable=False
    )  # Initial entry lots
    entry_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    sl: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    initial_sl: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    tp1: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    tp2: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    exit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)

    entry_spread_points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    slippage_points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    gross_pnl: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    commission: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    swap: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    net_pnl: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )

    r_multiple: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 2), nullable=True)
    peak_unrealized_r: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 2), nullable=True)
    peak_unrealized_usd: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    mae_r: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 2), nullable=True)
    mfe_r: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 2), nullable=True)
    exit_reason: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True
    )  # TP_HIT, SL_HIT, TRAIL_SL, MANUAL_MOBILE, KILL_SWITCH

    strategy_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    combination_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    feature_snapshot_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(128), unique=True, nullable=True, index=True
    )
    order_comment_hash: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True
    )  # Short hash of idempotency_key embedded in MT5 order comment for write-ahead crash recovery
    strategy_ids_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signal_source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    arbiter_decision_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    entry_order_type: Mapped[str] = mapped_column(
        String(16), default="MARKET", nullable=False
    )  # MARKET, LIMIT
    detected_patterns_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_analysis_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    loss_postmortem_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    audit_trail_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Strategy Lab trades: managed live with the exact exits that were backtested
    targets_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # swing targets, nearest first
    targets_hit: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    exit_profile_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signal_tf: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)

    opened_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    staged_expires_at_utc: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at_utc: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PairPatternMemory(Base):
    """Per-pair price-action pattern scorecard and self-learning memory (GOLD# vs BTCUSD# isolated)."""

    __tablename__ = "pair_pattern_memory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # GOLD# or BTCUSD#
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)  # SCALP or SWING
    pattern_signature: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    session_tag: Mapped[str] = mapped_column(String(32), default="ALL", nullable=False)
    wins: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    win_rate_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.00"), nullable=False
    )
    avg_r_multiple: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    net_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(32), default="NEUTRAL", nullable=False
    )  # PROVEN_EDGE, NEUTRAL, BLOCKED_TRAP
    last_ai_lesson: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class LearnedPairRule(Base):
    """Self-learning JSON filter rules produced by offline AI postmortems."""

    __tablename__ = "learned_pair_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)  # SCALP or SWING
    status: Mapped[str] = mapped_column(
        String(16), default="CANDIDATE", nullable=False
    )  # CANDIDATE, LIVE, LOCKED, DEPRECATED
    condition_json: Mapped[str] = mapped_column(Text, nullable=False)
    action_json: Mapped[str] = mapped_column(Text, nullable=False)
    origin_loss_ids_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    backtest_net_improvement_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.00"), nullable=False
    )
    profit_factor_before: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    profit_factor_after: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    net_r_delta: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    winners_preserved_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("100.00"), nullable=False
    )
    avoided_losses_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    trigger_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    recent_profit_factor: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    shadow_scorecard_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shadow_occurrences: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    shadow_benefit_r: Mapped[Decimal] = mapped_column(
        Numeric(8, 2), default=Decimal("0.00"), nullable=False
    )
    shadow_ci_low: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    shadow_ci_high: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    last_scored_at_utc: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    contradicts_rule_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    fdr_q_value: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 5), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class TelegramRecipient(Base):
    """Subscribers authorized to receive setup cards, executions, and reports."""

    __tablename__ = "telegram_recipients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    phone_number: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True
    )
    chat_id: Mapped[Optional[str]] = mapped_column(
        String(64), unique=True, nullable=True, index=True
    )
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    receive_setups: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    receive_executions: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    receive_reports: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    invite_token: Mapped[Optional[str]] = mapped_column(
        String(64), unique=True, nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class SystemHealthEvent(Base):
    """Operational audit log for safety bridges, disconnects, and recon events."""

    __tablename__ = "system_health_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_time_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False, index=True
    )
    account_type: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    component: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(16), default="INFO", nullable=False
    )  # INFO, WARNING, ERROR, CRITICAL
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    details_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class GeminiAnalysisReport(Base):
    """Supervisory AI market structure, regime analysis and trade plan thesis."""

    __tablename__ = "gemini_analysis_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_type: Mapped[str] = mapped_column(
        String(8), default="DEMO", nullable=False, index=True
    )  # DEMO or LIVE
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    scanned_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False, index=True
    )
    market_regime: Mapped[str] = mapped_column(
        String(32), nullable=False
    )  # TRENDING_UP, TRENDING_DOWN, RANGE_SWEEP, HIGH_VOLATILITY_CHOP, NEWS_BLACKOUT
    decision: Mapped[str] = mapped_column(
        String(32), nullable=False
    )  # EXECUTE_SCALP, EXECUTE_SWING, EXECUTE_BOTH, STAGE_PENDING, WAIT
    recommended_mode: Mapped[str] = mapped_column(
        String(16), default="NONE", nullable=False
    )  # SCALP, SWING, BOTH, NONE
    confidence: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), default=Decimal("0.00"), nullable=False
    )  # 0.00 to 1.00
    entry_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    stop_loss: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    tp1: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    tp2: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    news_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    thesis_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    execution_status: Mapped[str] = mapped_column(
        String(32), default="PLANNED", nullable=False
    )  # EXECUTED, PLANNED, WAITING, NEWS_BLACKOUT, REJECTED, MONITOR_ONLY
    raw_snapshot_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    upcoming_setup_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    readiness_pct: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    watch_bias: Mapped[str] = mapped_column(String(32), default="NONE", nullable=False)
    # First Gemini 5-gate audit gate that did not PASS on a WAIT/PRE_TRIGGER (e.g. "GATE_2_MTF_STRUCTURE")
    wait_gate: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    wait_gate_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class MacroNewsEvent(Base):
    """High-impact economic calendar events and Tier-1 blackout schedule."""

    __tablename__ = "macro_news_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_time_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False, index=True)  # USD, EUR, GBP, JPY
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    impact: Mapped[str] = mapped_column(
        String(16), default="HIGH", nullable=False
    )  # HIGH, MEDIUM, LOW
    forecast: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    previous: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    actual: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


# Preserved non-destructively in Phase 2 (billing UI & /api/usage/* routes removed; tables retained for audit history)
class GeminiModelRateCard(Base):
    """Configurable rate card for Gemini token pricing (legacy table preserved non-destructively)."""

    __tablename__ = "gemini_model_rate_cards"

    model_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    input_per_1m_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), default=Decimal("0.7500"), nullable=False
    )
    output_per_1m_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), default=Decimal("3.7500"), nullable=False
    )
    cached_per_1m_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), default=Decimal("0.0750"), nullable=False
    )
    is_free_tier_eligible: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )



class GeminiUsageLedger(Base):
    """Detailed token consumption and USD cost accounting ledger for all Gemini API invocations."""

    __tablename__ = "gemini_usage_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False, index=True
    )
    ist_date: Mapped[str] = mapped_column(
        String(10), nullable=False, index=True
    )  # YYYY-MM-DD in Asia/Kolkata
    account_type: Mapped[str] = mapped_column(
        String(8), default="DEMO", nullable=False
    )  # DEMO or LIVE
    symbol: Mapped[str] = mapped_column(
        String(32), default="GLOBAL", nullable=False
    )  # e.g. GOLD#, EURUSD#, GLOBAL
    model_id: Mapped[str] = mapped_column(String(64), nullable=False)
    call_purpose: Mapped[str] = mapped_column(
        String(32), nullable=False
    )  # LIVE_SCAN, MANUAL_SCAN, SL_FORENSICS, RULE_VALIDATION, KEY_TEST
    billing_tier: Mapped[str] = mapped_column(
        String(16), default="PAID", nullable=False
    )  # PAID or FREE
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    thinking_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    estimated_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), default=Decimal("0.000000"), nullable=False
    )
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    http_status: Mapped[int] = mapped_column(Integer, default=200, nullable=False)
    report_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class PnlEpoch(Base):
    """Non-destructive P&L epoch ledger for 'Start Fresh' resets without deleting trade_ledger."""

    __tablename__ = "pnl_epochs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    epoch_label: Mapped[str] = mapped_column(String(128), nullable=False)
    started_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    ended_at_utc: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    starting_equity_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    ending_equity_usd: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(14, 2), nullable=True
    )
    archived_net_pnl: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), nullable=False
    )
    archived_trades_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    archived_win_rate_pct: Mapped[Decimal] = mapped_column(
        Numeric(6, 2), default=Decimal("0.00"), nullable=False
    )
    reset_reason: Mapped[str] = mapped_column(
        String(255), default="INITIAL", nullable=False
    )


class SystemSetting(Base):
    """Key-value store for system-level runtime state (e.g., pnl_reset_timestamp_utc)."""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )



class TradePlan(Base):
    """Two-Stage MTF Execution Plan (Stage A Gemini Plan -> Stage B Deterministic M1 Trigger)."""

    __tablename__ = "trade_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_type: Mapped[str] = mapped_column(String(8), default="DEMO", nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)  # SCALP or SWING
    direction: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY or SELL
    status: Mapped[str] = mapped_column(
        String(16), default="ARMED", nullable=False, index=True
    )  # ARMED, TRIGGERED, EXPIRED, INVALIDATED
    zone_low: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    zone_high: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    invalidation_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    required_trigger_type: Mapped[str] = mapped_column(
        String(32), default="M1_SWEEP_DISPLACEMENT", nullable=False
    )  # M1_SWEEP_DISPLACEMENT, M1_CHOCH, M1_ANY
    candidate_sl: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    candidate_tp1: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    candidate_tp2: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    candidates_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    htf_bias_consensus: Mapped[str] = mapped_column(String(16), default="NEUTRAL", nullable=False)
    setup_archetype: Mapped[str] = mapped_column(String(48), default="NONE", nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 2), default=Decimal("0.00"), nullable=False)
    report_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ttl_minutes: Mapped[int] = mapped_column(Integer, default=90, nullable=False)
    armed_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    expires_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    triggered_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    invalidation_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    thesis_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class TradeAutopsy(Base):
    """Phase 4 Forensic Trade Autopsy with strict pre-entry vs post-entry separation."""

    __tablename__ = "trade_autopsies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(16), default="LIVE", nullable=False, index=True)  # LIVE or BACKTEST
    trade_ledger_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    trade_feature_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    backtest_run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    backtest_trade_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    mistake_category: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), default="MEDIUM", nullable=False)  # LOW, MEDIUM, HIGH, CRITICAL
    avoidable_at_entry: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    evidence_text: Mapped[str] = mapped_column(Text, nullable=False)
    outcome_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pre_entry_packet_json: Mapped[str] = mapped_column(Text, nullable=False)
    post_entry_packet_json: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_rule_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False, index=True
    )


class StrategyConflict(Base):
    """Phase 2 audit log of opposing-direction strategy conflicts resolved by StrategyArbiter."""

    __tablename__ = "strategy_conflicts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    bar_time: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    htf_consensus: Mapped[str] = mapped_column(String(16), default="NEUTRAL", nullable=False)
    buy_candidates_json: Mapped[str] = mapped_column(Text, nullable=False)
    sell_candidates_json: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(String(16), default="WAIT", nullable=False)  # WAIT or PROCEED
    winning_direction: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False, index=True
    )


class TradeFeature(Base):
    """Phase 3 Versioned Feature Store (pre-entry vector strictly separated from outcome columns)."""

    __tablename__ = "trade_features"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    schema_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    dedup_key: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(16), default="LIVE", nullable=False, index=True)  # LIVE, PAPER, BACKTEST, BLOCKED
    status: Mapped[str] = mapped_column(String(16), default="TAKEN", nullable=False, index=True)  # TAKEN, BLOCKED
    trade_ledger_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    backtest_run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    combination_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    strategy_ids_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signal_source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    blocked_by_gate: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    blocked_by_rule_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    shadow_rule_hits_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    arbiter_decision_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Strictly pre-entry features (knowable BEFORE entry)
    entry_time_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    session: Mapped[str] = mapped_column(String(32), default="UNKNOWN", nullable=False)
    entry_hour_utc: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    weekday: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    htf_consensus: Mapped[str] = mapped_column(String(16), default="NEUTRAL", nullable=False)
    htf_per_tf_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    htf_bias_conflict: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    regime: Mapped[str] = mapped_column(String(32), default="UNKNOWN", nullable=False)
    m15_atr_14: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.0"), nullable=False)
    atr_percentile: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("50.0"), nullable=False)
    spread_pct_of_sl: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0"), nullable=False)
    sl_atr_mult: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0"), nullable=False)
    m15_swing_distance_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0"), nullable=False)
    planned_rr: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0"), nullable=False)
    adr_used_pct: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=Decimal("0.0"), nullable=False)
    dealing_range_pct: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=Decimal("50.0"), nullable=False)
    minutes_to_news: Mapped[int] = mapped_column(Integer, default=9999, nullable=False)
    trigger_type: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    m1_candle_stats_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    correlation_open_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    consecutive_losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0.0"), nullable=False)
    sl: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0.0"), nullable=False)
    tp1: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0.0"), nullable=False)
    tp2: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0.0"), nullable=False)

    # Strictly separated outcome columns (NEVER visible to rule proposal)
    realized_r: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    realized_pnl_usd: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    would_have_r: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    would_have_exit_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    counterfactual_resolved_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class LearningRun(Base):
    """Phase 3 reproducible audit log for every nightly / manual statistical learning cycle."""

    __tablename__ = "learning_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    completed_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="RUNNING", nullable=False)
    data_window_start_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    data_window_end_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    total_features_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    taken_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    blocked_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    counterfactuals_resolved: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    hypotheses_tested: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    fdr_alpha: Mapped[Decimal] = mapped_column(Numeric(6, 4), default=Decimal("0.1000"), nullable=False)
    promoted_to_shadow_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    promoted_to_live_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    demoted_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    rejected_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    over_filtering_alerts_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    seed: Mapped[int] = mapped_column(Integer, default=42, nullable=False)
    code_version: Mapped[str] = mapped_column(String(32), default="v4.0", nullable=False)
    summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ParamSet(Base):
    """Phase 3.7 versioned walk-forward optimized parameter set (PAPER/SHADOW until explicitly approved)."""

    __tablename__ = "param_sets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="SHADOW", nullable=False, index=True)
    params_json: Mapped[str] = mapped_column(Text, nullable=False)
    train_expectancy_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0"), nullable=False)
    oos_expectancy_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0"), nullable=False)
    stability_score: Mapped[Decimal] = mapped_column(Numeric(6, 4), default=Decimal("0.0"), nullable=False)
    sample_trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    walk_forward_summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    approved_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    approved_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class ValidatedLesson(Base):
    """Phase 3.8 validated lessons memory injected (top-K token-budgeted) into Gemini prompts."""

    __tablename__ = "validated_lessons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)
    regime: Mapped[str] = mapped_column(String(32), default="ALL", nullable=False)
    lesson_text: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_ids_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    stats_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE", nullable=False, index=True)  # ACTIVE, EXPIRED, RETIRED
    expires_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class RiskGovernorState(Base):
    """Persisted single-authority drawdown baselines and pause/lock state per account_type (V5 Phase 1)."""

    __tablename__ = "risk_governor_state"

    account_type: Mapped[str] = mapped_column(String(8), primary_key=True)  # DEMO or LIVE
    daily_anchor_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    daily_baseline_equity: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"), nullable=False)
    weekly_anchor_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    weekly_baseline_equity: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"), nullable=False)
    peak_equity: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"), nullable=False)
    pause_until_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    pause_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    daily_halt_until_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    weekly_lock_until_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    weekly_lock_ack_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    monthly_review_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_breach_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Set when the operator leaves HALTED: only losses closed after this count toward the losing-streak stop
    loss_streak_reset_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class DataQualityReport(Base):
    """Persisted OHLCV data quality audit report per (symbol, timeframe) (V5 Phase 2)."""

    __tablename__ = "data_quality_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), default="MT5_BROKER", nullable=False)
    bars_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    start_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    end_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ohlc_anomaly_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    non_positive_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    gap_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_gap_hours: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    spread_outlier_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    median_spread_points: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    p95_spread_points: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    issues_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    warnings_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    data_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)


class SpreadCostProfile(Base):
    """Time-of-day live & historical spread profile per (symbol, hour_utc, session_tag) (V5 Phase 2)."""

    __tablename__ = "spread_cost_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    hour_utc: Mapped[int] = mapped_column(Integer, nullable=False, index=True)  # 0..23
    session_tag: Mapped[str] = mapped_column(String(32), default="ALL", nullable=False, index=True)
    sample_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    mean_spread_points: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    median_spread_points: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    p95_spread_points: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    max_spread_points: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    source: Mapped[str] = mapped_column(String(24), default="LIVE_TICK", nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class SymbolCostSpec(Base):
    """Recorded broker commission and swap specs per symbol from MT5 symbol_info (V5 Phase 2)."""

    __tablename__ = "symbol_cost_specs"

    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    commission_per_lot_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0.0000"), nullable=False)
    swap_long: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0.0000"), nullable=False)
    swap_short: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0.0000"), nullable=False)
    three_day_swap_day: Mapped[int] = mapped_column(Integer, default=2, nullable=False)  # 2 = Wednesday
    contract_size: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("100.0000"), nullable=False)
    tick_size: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0.010000"), nullable=False)
    tick_value: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("1.000000"), nullable=False)
    digits: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    source: Mapped[str] = mapped_column(String(24), default="MT5_SYMBOL_INFO", nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


# ---------------------------------------------------------------------------
# V5 Phase 4 — Module D: Automated Strategy Factory & Append-Only Results DB
# ---------------------------------------------------------------------------


class StrategyDefinition(Base):
    """Versioned registry of Strategy implementations evaluated by the Strategy Factory."""

    __tablename__ = "strategy_definitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(32), default="1.0.0", nullable=False)
    params_schema_json: Mapped[str] = mapped_column(Text, nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class Combination(Base):
    """Canonical parameterised strategy combination keyed by deterministic SHA-256 `combo_hash`."""

    __tablename__ = "combinations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    combo_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    params_json: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    signal_tf: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    trigger_tf: Mapped[str] = mapped_column(String(16), default="M15", nullable=False)
    htf_filter: Mapped[str] = mapped_column(String(32), default="NONE", nullable=False)
    session_window: Mapped[str] = mapped_column(String(48), default="ALL", nullable=False, index=True)
    days_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    news_filter_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    entry_rule_json: Mapped[str] = mapped_column(Text, nullable=False)
    sl_rule_json: Mapped[str] = mapped_column(Text, nullable=False)
    tp_rule_json: Mapped[str] = mapped_column(Text, nullable=False)
    exit_profile_json: Mapped[str] = mapped_column(Text, nullable=False)
    regime_filter_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class FactoryRun(Base):
    """Audit record for a Strategy Factory search + validation run, including trial counts and holdout access log."""

    __tablename__ = "factory_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_family: Mapped[str] = mapped_column(String(64), default="ALL", nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), default="GOLD#", nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(16), default="M15", nullable=False)
    started_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    finished_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    data_version: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    code_version_git_sha: Mapped[str] = mapped_column(String(64), default="unknown", nullable=False)
    search_space_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    n_trials: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # grid + Optuna trials in this run
    total_trials_cumulative: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # incl. prior runs for family
    holdout_access_log_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # immutable audit of every holdout unlock
    gate_summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="RUNNING", nullable=False, index=True)


class FactoryBacktestResult(Base):
    """Append-only statistical evaluation record per (combination_id, run_id, window_type).

    Never update past statistics; every new run appends new rows with a new `run_id`.
    """

    __tablename__ = "backtest_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    combination_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("combinations.id"), nullable=False, index=True
    )
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("factory_runs.id"), nullable=False, index=True
    )
    window_type: Mapped[str] = mapped_column(
        String(16), nullable=False, index=True
    )  # IS | WF_OOS | HOLDOUT | STRESS | LIVE_SHADOW
    period_start_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    period_end_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    win_rate: Mapped[Decimal] = mapped_column(Numeric(7, 4), default=Decimal("0.0000"), nullable=False)
    avg_win_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    avg_loss_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    expectancy_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    expectancy_ci_low: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    expectancy_ci_high: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    profit_factor: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0.0000"), nullable=False)
    sharpe: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    sortino: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    deflated_sharpe: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    max_dd_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    max_dd_pct: Mapped[Decimal] = mapped_column(Numeric(7, 4), default=Decimal("0.0000"), nullable=False)
    max_consecutive_losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    time_under_water_bars: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    avg_holding_minutes: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    mc_dd95_r: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    cost_share: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    net_pnl_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"), nullable=False)
    fdr_q: Mapped[Decimal] = mapped_column(Numeric(8, 5), default=Decimal("1.00000"), nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0.0000"), nullable=False, index=True)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    fail_reasons_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    equity_curve_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class CombinationLifecycle(Base):
    """Append-only lifecycle transitions for a Combination.

    Phase 4 cap: factory output NEVER exceeds `BACKTEST_PASSED`.
    Phase 5: manual promotions log `approved_by` + `approved_at_utc`; demotions are automatic.
    """

    __tablename__ = "combination_lifecycle"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    combination_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("combinations.id"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(24), default="CANDIDATE", nullable=False, index=True
    )  # CANDIDATE | BACKTEST_PASSED | VALIDATED | SHADOW | PAPER | DEMO | LIVE_SMALL | LIVE | PROBATION | RETIRED | REJECTED | INSUFFICIENT_DATA
    status_since_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    approved_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    approved_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class CombinationShadowSignal(Base):
    """Signal-only SHADOW execution log (ZERO orders sent to MT5) for Phase 5 promotion gating."""

    __tablename__ = "combination_shadow_signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    combination_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("combinations.id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default="SCALP", nullable=False)
    signal_time_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    sl: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    tp1: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    tp2: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    spread_points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    counterfactual_r: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    resolved_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class LivePerformance(Base):
    """Daily rolling live/demo performance rollup per Combination (populated in Phase 5/6)."""

    __tablename__ = "live_performance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    combination_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("combinations.id"), nullable=False, index=True
    )
    perf_date: Mapped[str] = mapped_column(String(16), nullable=False, index=True)  # YYYY-MM-DD UTC
    trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    net_r: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0.0000"), nullable=False)
    net_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"), nullable=False)
    rolling_expectancy_ci_low: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.0000"), nullable=False)
    drift_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class FactoryJob(Base):
    """Resumable MySQL-backed job queue for multiprocessing Strategy Factory workers (no Redis)."""

    __tablename__ = "factory_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("factory_runs.id"), nullable=False, index=True
    )
    combination_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    combo_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(24), default="DEV_EVAL", nullable=False)  # DEV_EVAL | STRESS | NEIGHBOR | HOLDOUT
    status: Mapped[str] = mapped_column(String(16), default="QUEUED", nullable=False, index=True)  # QUEUED | RUNNING | DONE | FAILED
    worker_pid: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    payload_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    started_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class LearningVersionSnapshot(Base):
    """Append-only versioned snapshot of every weekly learning change for 1-click rollback (V5 Phase 6)."""

    __tablename__ = "learning_version_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    change_type: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True
    )  # RULE_CHANGE | PARAM_VERSION | NEW_COMBINATION | RULE_RETIREMENT
    target_entity_type: Mapped[str] = mapped_column(String(32), nullable=False)  # LEARNED_RULE | PARAM_SET | COMBINATION
    target_entity_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    previous_state_json: Mapped[str] = mapped_column(Text, nullable=False)
    new_state_json: Mapped[str] = mapped_column(Text, nullable=False)
    applied_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    applied_by: Mapped[str] = mapped_column(String(64), default="weekly_learning", nullable=False)
    rolled_back_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rolled_back_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


# ==============================================================================
# AI STRATEGY LAB — AUTONOMOUS RESEARCH TABLES (Built on Phase 4 Factory & Phase 6)
# ==============================================================================

class AIStrategyProposal(Base):
    """Autonomous AI Strategy Lab proposal & notebook log entry.

    All backtest results reuse `factory_runs`, `combinations`, and `backtest_results`.
    NO AI path may ever create a `LIVE` or `LIVE_SMALL` lifecycle stage.
    """

    __tablename__ = "ai_strategy_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    proposal_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    parent_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("ai_strategy_proposals.id"), nullable=True, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(16), default="M15", nullable=False)
    setup_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    custom_python_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    selection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    context_snapshot_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), default="PROPOSED", nullable=False, index=True
    )  # PROPOSED | FILTERED_BY_RULE | DEDUPED | APPROVED | RUNNING | TESTED | REJECTED | FAILED
    filter_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    operator_review_status: Mapped[str] = mapped_column(
        String(24), default="PENDING", nullable=False, index=True
    )  # PENDING | APPROVED | REJECTED
    operator_review_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reviewed_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    factory_run_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("factory_runs.id"), nullable=True, index=True
    )
    combination_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("combinations.id"), nullable=True, index=True
    )
    created_by: Mapped[str] = mapped_column(String(64), default="ai_research_loop", nullable=False)
    llm_model: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class OperatorRule(Base):
    """Human-authored DO / DONT guidance rules enforced before factory testing and fed into AI prompts."""

    __tablename__ = "operator_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_text: Mapped[str] = mapped_column(Text, nullable=False)
    rule_type: Mapped[str] = mapped_column(String(16), default="DONT", nullable=False, index=True)  # DO | DONT
    scope_pair: Mapped[str] = mapped_column(String(32), default="ALL", nullable=False, index=True)
    scope_setup: Mapped[str] = mapped_column(String(64), default="ALL", nullable=False, index=True)
    scope_session: Mapped[str] = mapped_column(String(32), default="ALL", nullable=False, index=True)
    matcher_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), default="operator", nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    confirmed_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    confirmed_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class AIResearchConfig(Base):
    """Singleton persisted configuration & state for the AI Strategy Lab autonomous scheduler."""

    __tablename__ = "ai_research_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    is_running: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    daily_trial_budget: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    daily_token_budget: Mapped[int] = mapped_column(Integer, default=100000, nullable=False)
    new_setup_budget_pct: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    auto_test_proposals: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    allow_cross_asset_setups: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enabled_pairs_json: Mapped[str] = mapped_column(
        Text, default='["GOLD#","EURUSD#","GBPUSD#","USDJPY#","BTCUSD#"]', nullable=False
    )
    enabled_setups_json: Mapped[str] = mapped_column(
        Text,
        default='["liquidity_sweep_fvg_v1","session_breakout_v1","ema_pullback_v1","crypto_volatility_squeeze_v1"]',
        nullable=False,
    )
    timeframes_json: Mapped[str] = mapped_column(Text, default='["M15","H1"]', nullable=False)
    research_focus: Mapped[str] = mapped_column(String(24), default="ALL", nullable=False)  # ALL | BREAKOUT_RETEST
    auto_demo_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    cycle_interval_sec: Mapped[int] = mapped_column(Integer, default=300, nullable=False)
    last_cycle_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_cycle_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    llm_consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    llm_backoff_until_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    llm_last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    daily_digest_hour_utc: Mapped[int] = mapped_column(Integer, default=21, nullable=False)
    last_digest_sent_date_utc: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    active_lock_owner: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    active_lock_acquired_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_weekly_backfill_date_utc: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    dq_blocked_pairs_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class AIInventedSetup(Base):
    """AI-invented trading setup family composed strictly from Building-Block DSL JSON (zero free code)."""

    __tablename__ = "ai_invented_setups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    family_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)  # ai_dsl_<10hex>
    logic_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    symbol_scope: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    asset_class: Mapped[str] = mapped_column(String(24), default="FOREX", nullable=False)
    dsl_json: Mapped[str] = mapped_column(Text, nullable=False)
    plain_english_logic: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    llm_model: Mapped[str] = mapped_column(String(64), default="gemini-3.6-flash", nullable=False)
    source: Mapped[str] = mapped_column(String(32), default="LLM_NEW_SETUP", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE", nullable=False, index=True)  # ACTIVE | KEPT | BANNED
    operator_rule_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("operator_rules.id"), nullable=True
    )
    ban_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )






class StrategyResearchLog(Base):
    """Per-pair, per-timeframe factory research memory & DSL-hash deduplication log."""

    __tablename__ = "strategy_research_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pair: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    family: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    tf: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    dsl_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    pf: Mapped[float] = mapped_column(Numeric(10, 4), default=0.0, nullable=False)
    expectancy: Mapped[float] = mapped_column(Numeric(12, 4), default=0.0, nullable=False)
    max_dd: Mapped[float] = mapped_column(Numeric(10, 4), default=0.0, nullable=False)
    trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # PASS | FAIL | SKIPPED_DUP
    fail_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)


class StrategyWallet(Base):
    """Auto-managed DEMO Strategy Wallet for passing Auto-Research strategies (LIVE promotion strictly manual)."""

    __tablename__ = "strategy_wallet"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    combination_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("combinations.id"), nullable=True, index=True
    )
    proposal_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("ai_strategy_proposals.id"), nullable=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    dsl_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="DEMO_ACTIVE", nullable=False, index=True)  # DEMO_ACTIVE | DEMO_PAUSED | RETIRED
    demo_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    min_lot_only: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    live_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)  # Always False on auto-add; LIVE is manual
    backtest_pf: Mapped[float] = mapped_column(Numeric(10, 4), default=0.0, nullable=False)
    backtest_expectancy_r: Mapped[float] = mapped_column(Numeric(12, 4), default=0.0, nullable=False)
    backtest_max_dd_pct: Mapped[float] = mapped_column(Numeric(10, 4), default=0.0, nullable=False)
    backtest_trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Out-of-sample details shown on the strategy card, and the cash risk of the smallest order
    backtest_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    demo_trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    demo_expectancy_r: Mapped[float] = mapped_column(Numeric(12, 4), default=0.0, nullable=False)
    retire_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False, index=True)
    updated_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )
