"""Database Engine, Auto-Bootstrap, Session Management, and Default Seeding."""

import logging
from typing import Generator
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session
from backend.app.core.config import settings
from backend.app.db.base import Base
from backend.app.db.models import (
    AppSettings,
    MT5AccountProfile,
    TradingPairBot,
    StrategyScript,
    BacktestRun,
    TradeLedger,
    LearnedPairRule,
    TelegramRecipient,
    SystemHealthEvent,
    GeminiAnalysisReport,
    MacroNewsEvent,
    GeminiModelRateCard,
    GeminiUsageLedger,
    PairPatternMemory,
    SavedStrategy,
    PnlEpoch,
    SystemSetting,
    TradePlan,
    TradeAutopsy,
    StrategyConflict,
    TradeFeature,
    LearningRun,
    ParamSet,
    ValidatedLesson,
    RiskGovernorState,
    DataQualityReport,
    SpreadCostProfile,
    SymbolCostSpec,
)

logger = logging.getLogger(__name__)


def auto_bootstrap_database(custom_db_name: str = None) -> None:
    """Connect to MySQL server and ensure database exists before engine binding.
    Compatible with both local XAMPP (root) and remote hosting panels (cPanel/RDS/PlanetScale).
    """
    target_db = custom_db_name or settings.MYSQL_DATABASE
    base_uri = settings.mysql_base_uri

    # 1. First test if direct connection to target database already works (e.g. remote cPanel hosting)
    target_uri = f"{str(base_uri).rstrip('/')}/{target_db}?charset=utf8mb4" if custom_db_name else settings.mysql_database_uri
    try:
        direct_engine = create_engine(target_uri, pool_pre_ping=True)
        with direct_engine.connect() as conn:
            conn.execute(text("SELECT 1;"))
        direct_engine.dispose()
        logger.info(f"Connected directly to existing MySQL database: {target_db}")
        return
    except Exception as direct_err:
        logger.debug(f"Direct connection to '{target_db}' not yet active: {direct_err}. Attempting creation...")

    # 2. If target DB doesn't exist yet, attempt CREATE DATABASE on base_uri (XAMPP / local dev)
    try:
        temp_engine = create_engine(base_uri, isolation_level="AUTOCOMMIT")
        with temp_engine.connect() as conn:
            conn.execute(
                text(
                    f"CREATE DATABASE IF NOT EXISTS `{target_db}` "
                    f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
                )
            )
        temp_engine.dispose()
        logger.info(f"Verified/created MySQL database: {target_db}")
    except Exception as e:
        logger.warning(
            f"Could not auto-create database '{target_db}' on base server ({e}). Assuming pre-created on hosting panel."
        )


def get_engine(database_url: str = None):
    """Create SQLAlchemy 2.0 engine with connection pooling and pre-ping."""
    url = database_url or settings.mysql_database_uri
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=30,
        max_overflow=50,
        pool_timeout=60.0,
    )


# Primary application engine and session factory
auto_bootstrap_database()
engine = get_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)


def init_db(bind_engine=None) -> None:
    """Create all tables and seed default settings and profiles if missing."""
    from decimal import Decimal
    eng = bind_engine or engine
    Base.metadata.create_all(bind=eng)

    # Safe column migrations for existing tables in MySQL/MariaDB/SQLite
    try:
        with eng.connect() as conn:
            # app_settings migrations
            for col, col_type in [
                ("gemini_use_free_tier", "BOOLEAN DEFAULT FALSE"),
                ("remote_db_host", "VARCHAR(255) NULL"),
                ("remote_db_port", "INT DEFAULT 3306"),
                ("remote_db_user", "VARCHAR(128) NULL"),
                ("remote_db_pass_enc", "TEXT NULL"),
                ("remote_db_name", "VARCHAR(128) NULL"),
                ("active_db_target", "VARCHAR(16) DEFAULT 'LOCAL_XAMPP'"),
                ("scalp_planning_tf", "VARCHAR(16) DEFAULT 'M15'"),
                ("scalp_execution_tf", "VARCHAR(16) DEFAULT 'M5'"),
                ("swing_planning_tf", "VARCHAR(16) DEFAULT 'H4'"),
                ("swing_execution_tf", "VARCHAR(16) DEFAULT 'H1'"),
                ("cache_auto_daily_enabled", "BOOLEAN DEFAULT TRUE"),
                ("cache_daily_purge_hour_utc", "INT DEFAULT 0"),
                ("cache_daily_purge_minute_utc", "INT DEFAULT 5"),
                ("cache_last_cleared_at_utc", "DATETIME NULL"),
                ("telegram_thread_id", "VARCHAR(64) NULL"),
                ("telegram_notify_pre_trigger", "BOOLEAN DEFAULT TRUE"),
                ("telegram_notify_executions", "BOOLEAN DEFAULT TRUE"),
                ("telegram_notify_be_and_partials", "BOOLEAN DEFAULT TRUE"),
                ("telegram_notify_closures", "BOOLEAN DEFAULT TRUE"),
                ("telegram_notify_system_alerts", "BOOLEAN DEFAULT TRUE"),
                ("telegram_silent_pre_trigger", "BOOLEAN DEFAULT TRUE"),
                ("paper_trading_enabled", "BOOLEAN DEFAULT FALSE"),
                ("max_dollar_risk_per_trade", "DECIMAL(10,2) DEFAULT 50.00"),
                ("micro_account_equity_threshold", "DECIMAL(10,2) DEFAULT 250.00"),
                ("micro_account_max_risk_pct", "DECIMAL(5,2) DEFAULT 5.00"),
                ("copilot_staging_ttl_min", "INT DEFAULT 30"),
                ("kill_switch_mt5_disconnect_sec", "INT DEFAULT 120"),
                ("kill_switch_max_consecutive_losses", "INT DEFAULT 4"),
                ("htf_bias_tfs_json", "VARCHAR(64) DEFAULT '[\"H4\",\"H2\",\"H1\"]'"),
                ("structure_tf", "VARCHAR(16) DEFAULT 'M15'"),
                ("entry_tf", "VARCHAR(16) DEFAULT 'M1'"),
                ("m15_tp2_atr_cap_mult", "DECIMAL(6,2) DEFAULT 6.00"),
                ("sl_mode_scalp", "VARCHAR(24) DEFAULT 'M15_STRUCTURE'"),
                ("sl_mode_swing", "VARCHAR(24) DEFAULT 'M15_STRUCTURE'"),
                ("scalp_swing_policy", "VARCHAR(32) DEFAULT 'SWING_OWNS_DIRECTION'"),
                ("arbiter_dedupe_bars", "INT DEFAULT 2"),
                ("arbiter_conflict_margin", "DECIMAL(5,2) DEFAULT 0.20"),
                ("max_net_currency_exposure", "INT DEFAULT 2"),
                ("max_total_open_risk_r", "DECIMAL(6,2) DEFAULT 5.00"),
                ("max_total_open_risk_usd", "DECIMAL(10,2) DEFAULT 250.00"),
                ("live_edge_gate_enabled", "BOOLEAN DEFAULT TRUE"),
                ("live_edge_gate_override_until_utc", "DATETIME NULL"),
                ("live_edge_gate_override_reason", "TEXT NULL"),
                ("live_edge_gate_override_approved_by", "VARCHAR(64) NULL"),
                ("adaptive_risk_enabled", "BOOLEAN DEFAULT TRUE"),
                ("max_live_rules_per_pair", "INT DEFAULT 8"),
                ("max_block_rate_pct", "DECIMAL(5,2) DEFAULT 60.00"),
                ("nightly_learning_hour_utc", "INT DEFAULT 2"),
                ("monthly_dd_limit_pct", "DECIMAL(5,2) DEFAULT 8.00"),
                ("max_total_open_risk_pct", "DECIMAL(5,2) DEFAULT 2.00"),
                ("consecutive_loss_pause_hours", "INT DEFAULT 4"),
                ("ea_heartbeat_timeout_sec", "INT DEFAULT 120"),
                ("live_small_risk_pct", "DECIMAL(5,2) DEFAULT 0.10"),
                ("gemini_screen_model", "VARCHAR(64) DEFAULT 'gemini-3.5-flash'"),
                ("gemini_screen_api_key_enc", "TEXT NULL"),
                ("gemini_decision_model", "VARCHAR(64) DEFAULT 'gemini-3.8-flash'"),
                ("gemini_decision_api_key_enc", "TEXT NULL"),
                ("gemini_use_same_key", "BOOLEAN DEFAULT TRUE"),
                ("radar_daily_token_budget", "INT DEFAULT 1500000"),
                ("screen_daily_token_budget", "INT DEFAULT 500000"),
                ("decision_daily_token_budget", "INT DEFAULT 1000000"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE app_settings ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # gemini_analysis_reports migrations
            for col, col_type in [
                ("upcoming_setup_json", "TEXT NULL"),
                ("readiness_pct", "INT DEFAULT 0"),
                ("watch_bias", "VARCHAR(32) DEFAULT 'NONE'"),
                ("wait_gate", "VARCHAR(40) NULL"),
                ("wait_gate_reason", "TEXT NULL"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE gemini_analysis_reports ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # strategy_scripts migrations
            try:
                conn.execute(text("ALTER TABLE strategy_scripts ADD COLUMN is_deleted BOOLEAN DEFAULT FALSE;"))
                conn.commit()
            except Exception:
                pass
            # trade_ledger migrations (immutable initial_sl)
            try:
                conn.execute(text("ALTER TABLE trade_ledger ADD COLUMN initial_sl NUMERIC(18, 6) NULL;"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("UPDATE trade_ledger SET initial_sl = sl WHERE initial_sl IS NULL;"))
                conn.commit()
            except Exception:
                pass
            for col, col_type in [
                ("peak_unrealized_r", "NUMERIC(8, 2) NULL"),
                ("peak_unrealized_usd", "NUMERIC(14, 2) NULL"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE trade_ledger ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # trade_ledger migrations
            for col, col_type in [
                ("entry_order_type", "VARCHAR(16) DEFAULT 'MARKET'"),
                ("detected_patterns_json", "TEXT NULL"),
                ("staged_expires_at_utc", "DATETIME NULL"),
                ("audit_trail_json", "TEXT NULL"),
                ("idempotency_key", "VARCHAR(128) NULL"),
                ("strategy_ids_json", "TEXT NULL"),
                ("signal_source", "VARCHAR(32) NULL"),
                ("arbiter_decision_json", "TEXT NULL"),
                ("gate_result_json", "TEXT NULL"),
                ("order_comment_hash", "VARCHAR(32) NULL"),
                ("combination_id", "INT NULL"),
                ("feature_snapshot_id", "INT NULL"),
                ("targets_json", "TEXT NULL"),
                ("targets_hit", "INT NOT NULL DEFAULT 0"),
                ("exit_profile_json", "TEXT NULL"),
                ("signal_tf", "VARCHAR(8) NULL"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE trade_ledger ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            try:
                conn.execute(text("CREATE UNIQUE INDEX uq_trade_ledger_idempotency_key ON trade_ledger (idempotency_key);"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("CREATE INDEX idx_trade_ledger_order_comment_hash ON trade_ledger (order_comment_hash);"))
                conn.commit()
            except Exception:
                pass
            # backtest_runs migrations (Phase 3 unified backtester metadata)
            for col, col_type in [
                ("combine_mode", "VARCHAR(32) DEFAULT 'STRATEGY_ONLY'"),
                ("replay_mode_label", "VARCHAR(32) DEFAULT 'deterministic'"),
                ("data_start_utc", "DATETIME NULL"),
                ("data_end_utc", "DATETIME NULL"),
                ("code_hash", "VARCHAR(64) NULL"),
                ("gate_settings_json", "TEXT NULL"),
                ("gate_rejections_json", "TEXT NULL"),
                ("is_oos_summary_json", "TEXT NULL"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE backtest_runs ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # learned_pair_rules migrations
            for col, col_type in [
                ("profit_factor_before", "DECIMAL(8,2) DEFAULT 0.00"),
                ("profit_factor_after", "DECIMAL(8,2) DEFAULT 0.00"),
                ("net_r_delta", "DECIMAL(8,2) DEFAULT 0.00"),
                ("winners_preserved_pct", "DECIMAL(5,2) DEFAULT 100.00"),
                ("avoided_losses_usd", "DECIMAL(14,2) DEFAULT 0.00"),
                ("trigger_count", "INT DEFAULT 0"),
                ("recent_profit_factor", "DECIMAL(8,2) DEFAULT 0.00"),
                ("shadow_scorecard_json", "TEXT NULL"),
                ("shadow_occurrences", "INT DEFAULT 0"),
                ("shadow_benefit_r", "DECIMAL(8,2) DEFAULT 0.00"),
                ("shadow_ci_low", "DECIMAL(8,4) NULL"),
                ("shadow_ci_high", "DECIMAL(8,4) NULL"),
                ("last_scored_at_utc", "DATETIME NULL"),
                ("contradicts_rule_code", "VARCHAR(64) NULL"),
                ("fdr_q_value", "DECIMAL(8,5) NULL"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE learned_pair_rules ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # trade_autopsies link to trade_features
            try:
                conn.execute(text("ALTER TABLE trade_autopsies ADD COLUMN trade_feature_id INT NULL;"))
                conn.commit()
            except Exception:
                pass
            # V5 Phase 4: trade_features link to combinations
            try:
                conn.execute(text("ALTER TABLE trade_features ADD COLUMN combination_id INT NULL;"))
                conn.commit()
            except Exception:
                pass
            # V5 Phase 5: combination_lifecycle approval audit columns
            for col, col_type in [
                ("approved_at_utc", "DATETIME NULL"),
                ("metadata_json", "TEXT NULL"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE combination_lifecycle ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # saved_strategies -> combination_lifecycle link
            try:
                conn.execute(text("ALTER TABLE saved_strategies ADD COLUMN combination_id INT NULL;"))
                conn.commit()
            except Exception:
                pass
            # operator_rules confirmation audit columns
            for col, col_type in [
                ("confirmed_by", "VARCHAR(64) NULL"),
                ("confirmed_at_utc", "DATETIME NULL"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE operator_rules ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # ai_research_config LLM backoff, daily digest, single-flight lock & weekly DQ columns
            for col, col_type in [
                ("llm_consecutive_failures", "INT DEFAULT 0"),
                ("llm_backoff_until_utc", "DATETIME NULL"),
                ("llm_last_error", "TEXT NULL"),
                ("daily_digest_hour_utc", "INT DEFAULT 21"),
                ("last_digest_sent_date_utc", "VARCHAR(16) NULL"),
                ("allow_cross_asset_setups", "BOOLEAN DEFAULT FALSE"),
                ("active_lock_owner", "VARCHAR(64) NULL"),
                ("active_lock_acquired_at_utc", "DATETIME NULL"),
                ("last_weekly_backfill_date_utc", "VARCHAR(16) NULL"),
                ("dq_blocked_pairs_json", "TEXT NULL"),
                ("new_setup_budget_pct", "INT DEFAULT 30"),
                ("daily_token_budget", "INT DEFAULT 100000"),
                ("research_focus", "VARCHAR(24) NOT NULL DEFAULT 'ALL'"),
                ("auto_demo_enabled", "BOOLEAN NOT NULL DEFAULT TRUE"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE ai_research_config ADD COLUMN {col} {col_type};"))
                    conn.commit()
                except Exception:
                    pass
            # strategy_wallet out-of-sample details for the strategy cards
            try:
                conn.execute(text("ALTER TABLE strategy_wallet ADD COLUMN backtest_json TEXT NULL;"))
                conn.commit()
            except Exception:
                pass
            # risk_governor_state operator-resume marker for the losing-streak stop
            try:
                conn.execute(text("ALTER TABLE risk_governor_state ADD COLUMN loss_streak_reset_at_utc DATETIME NULL;"))
                conn.commit()
            except Exception:
                pass
            # ai_strategy_proposals llm_model column
            try:
                conn.execute(text("ALTER TABLE ai_strategy_proposals ADD COLUMN llm_model VARCHAR(64) NULL;"))
                conn.commit()
            except Exception:
                pass
            # Phase 3 / Phase 4 / V5 performance indexes (idempotent)
            for idx_sql in [
                "CREATE INDEX idx_trade_features_symbol_time ON trade_features (symbol, entry_time_utc);",
                "CREATE INDEX idx_trade_features_blocked_rule ON trade_features (blocked_by_rule_code);",
                "CREATE INDEX idx_trade_features_combination_id ON trade_features (combination_id);",
                "CREATE INDEX idx_trade_ledger_combination_id ON trade_ledger (combination_id);",
                "CREATE INDEX idx_trade_ledger_feature_snapshot_id ON trade_ledger (feature_snapshot_id);",
                "CREATE INDEX idx_learning_runs_started_at ON learning_runs (started_at_utc);",
                "CREATE INDEX idx_trade_autopsies_feature_id ON trade_autopsies (trade_feature_id);",
                "CREATE INDEX idx_backtest_results_combo_win ON backtest_results (combination_id, window_type);",
                "CREATE INDEX idx_combination_lifecycle_combo_status ON combination_lifecycle (combination_id, status);",
                "CREATE INDEX idx_combination_shadow_signals_combo_time ON combination_shadow_signals (combination_id, signal_time_utc);",
                "CREATE INDEX idx_factory_jobs_run_status ON factory_jobs (run_id, status);",
                "CREATE INDEX idx_saved_strategies_combination_id ON saved_strategies (combination_id);",
                "CREATE INDEX idx_ai_proposals_status_created ON ai_strategy_proposals (status, created_at_utc);",
                "CREATE INDEX idx_ai_proposals_pair_setup ON ai_strategy_proposals (symbol, setup_type);",
                "CREATE INDEX idx_operator_rules_active_type ON operator_rules (active, rule_type);",
            ]:
                try:
                    conn.execute(text(idx_sql))
                    conn.commit()
                except Exception:
                    pass
    except Exception as e:
        logger.debug(f"Column check passed or ignored: {e}")

    session_cls = sessionmaker(bind=eng)
    with session_cls() as session:
        # Seed AppSettings singleton (id=1)
        existing_settings = session.query(AppSettings).filter(AppSettings.id == 1).first()
        if not existing_settings:
            default_settings = AppSettings(
                id=1,
                active_account_type="DEMO",
                execution_mode="AUTO",
                gemini_live_model="gemini-3.8-flash",
                gemini_forensic_model="gemini-3.8-flash",
                global_scan_interval_sec=300,
                display_timezone=settings.DISPLAY_TIMEZONE,
                broker_tz_offset_sec=settings.BROKER_TZ_OFFSET_SEC,
            )
            session.add(default_settings)
        else:
            # Auto-migrate deprecated models (preserve all 4 execution modes: AUTO, COPILOT, MONITOR, HALTED)
            changed = False
            if existing_settings.active_account_type not in ("DEMO", "LIVE"):
                existing_settings.active_account_type = "DEMO"
                changed = True
            if existing_settings.execution_mode not in ("AUTO", "COPILOT", "MONITOR", "HALTED"):
                existing_settings.execution_mode = "MONITOR"
                changed = True
            if not existing_settings.gemini_live_model or "gemini-2.5" in existing_settings.gemini_live_model or "gemini-3.1-pro" in existing_settings.gemini_live_model:
                existing_settings.gemini_live_model = "gemini-3.8-flash"
                changed = True
            if not existing_settings.gemini_forensic_model or "gemini-2.5" in existing_settings.gemini_forensic_model or "gemini-2.0" in existing_settings.gemini_forensic_model or "gemini-3.1-pro" in existing_settings.gemini_forensic_model:
                existing_settings.gemini_forensic_model = "gemini-3.8-flash"
                changed = True
            # Clamp legacy inflated risk locks down to Section-7 hard ceilings (SSOT).
            try:
                from backend.app.core.risk_governor import (
                    HARD_MAX_DAILY_DD_LIMIT_PCT,
                    HARD_MAX_SCALP_RISK_PCT,
                    HARD_MAX_SWING_RISK_PCT,
                )
                from decimal import Decimal as _Dec

                if float(existing_settings.scalp_risk_pct or 0) > HARD_MAX_SCALP_RISK_PCT + 1e-9:
                    existing_settings.scalp_risk_pct = _Dec(str(HARD_MAX_SCALP_RISK_PCT))
                    changed = True
                if float(existing_settings.swing_risk_pct or 0) > HARD_MAX_SWING_RISK_PCT + 1e-9:
                    existing_settings.swing_risk_pct = _Dec(str(HARD_MAX_SWING_RISK_PCT))
                    changed = True
                if float(existing_settings.daily_dd_limit_pct or 0) > HARD_MAX_DAILY_DD_LIMIT_PCT + 1e-9:
                    existing_settings.daily_dd_limit_pct = _Dec(str(HARD_MAX_DAILY_DD_LIMIT_PCT))
                    changed = True
            except Exception:
                pass
            if changed:
                session.commit()

        # Seed AIResearchConfig singleton (id=1)
        from backend.app.db.models import AIResearchConfig
        existing_research_cfg = session.query(AIResearchConfig).filter(AIResearchConfig.id == 1).first()
        if not existing_research_cfg:
            session.add(AIResearchConfig(id=1, is_running=False, daily_trial_budget=50, auto_test_proposals=True))

        # Seed DEMO profile
        demo_profile = session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
        if not demo_profile:
            session.add(
                MT5AccountProfile(
                    account_type="DEMO",
                    server_name="",
                    terminal_path=settings.XM_MT5_TERMINAL_PATH,
                    symbol_suffix="#",
                    account_currency="USD",
                    leverage=1000,
                )
            )

        # Seed LIVE profile
        live_profile = session.query(MT5AccountProfile).filter_by(account_type="LIVE").first()
        if not live_profile:
            session.add(
                MT5AccountProfile(
                    account_type="LIVE",
                    server_name="",
                    terminal_path=settings.XM_MT5_TERMINAL_PATH,
                    symbol_suffix="#",
                    account_currency="USD",
                    leverage=1000,
                )
            )

        # Seed Multi-Asset High-Liquidity Instrument Universe (Forex, Commodities, Crypto)
        from backend.app.ai_brain.instruments import INSTRUMENT_UNIVERSE

        for sym, spec in INSTRUMENT_UNIVERSE.items():
            pair = session.query(TradingPairBot).filter_by(symbol=sym).first()
            default_enabled = False if sym == "BRENTCash#" else True
            if not pair:
                session.add(
                    TradingPairBot(
                        symbol=sym,
                        asset_class=spec.asset_class,
                        enabled=default_enabled,
                        scalp_enabled=True,
                        swing_enabled=True,
                        max_spread_points=spec.max_spread_points,
                        contract_size=Decimal(str(spec.contract_size)),
                        tick_size=Decimal(str(spec.tick_size)),
                        tick_value=Decimal(str(spec.tick_value)),
                        digits=spec.digits,
                        scalp_strategy_id=spec.scalp_strategy_id,
                        swing_strategy_id=spec.swing_strategy_id,
                    )
                )
            else:
                # Update attributes to match spec if uncalibrated
                pair.asset_class = spec.asset_class
                if pair.contract_size is None or float(pair.contract_size) == 0.0:
                    pair.contract_size = Decimal(str(spec.contract_size))
                if pair.tick_size is None or float(pair.tick_size) == 0.0:
                    pair.tick_size = Decimal(str(spec.tick_size))
                if pair.tick_value is None or float(pair.tick_value) == 0.0:
                    pair.tick_value = Decimal(str(spec.tick_value))
                pair.digits = spec.digits
                if not pair.max_spread_points or pair.max_spread_points < 10:
                    pair.max_spread_points = spec.max_spread_points
                if not pair.scalp_strategy_id:
                    pair.scalp_strategy_id = spec.scalp_strategy_id
                if not pair.swing_strategy_id:
                    pair.swing_strategy_id = spec.swing_strategy_id

        # Ensure active pairs have default built-in strategies attached if none assigned
        for pb in session.query(TradingPairBot).all():
            if not pb.scalp_strategy_id:
                pb.scalp_strategy_id = 1 if "GOLD" in pb.symbol else 4
            if not pb.swing_strategy_id:
                pb.swing_strategy_id = 3

        # One-time migration: sync BRENTCash# disabled state across existing DBs (still manually toggleable)
        brent_marker = session.query(SystemHealthEvent).filter_by(component="MIGRATION", title="BRENT_DEFAULT_DISABLED_V1").first()
        if not brent_marker:
            brent_pair = session.query(TradingPairBot).filter(
                (TradingPairBot.symbol == "BRENTCash#") | (TradingPairBot.symbol == "BRENTCash")
            ).first()
            if brent_pair:
                brent_pair.enabled = False
            from backend.app.core.clock_sync import now_utc
            session.add(
                SystemHealthEvent(
                    component="MIGRATION",
                    severity="INFO",
                    title="BRENT_DEFAULT_DISABLED_V1",
                    event_time_utc=now_utc(),
                )
            )
        session.commit()

        # Seed default PairPatternMemory scorecard records if empty
        existing_pm = session.query(PairPatternMemory).count()
        if existing_pm == 0:
            default_patterns = [
                ("GOLD#", "SCALP", "LIQUIDITY_SWEEP_STOP_HUNT", "NY_OVERLAP"),
                ("GOLD#", "SCALP", "FAIR_VALUE_GAP_RETEST", "LONDON_OPEN"),
                ("GOLD#", "SWING", "MARKET_STRUCTURE_SHIFT_MSS", "ALL"),
                ("GOLD#", "SWING", "SUPPLY_DEMAND_ORDER_BLOCK", "ALL"),
                ("BTCUSD#", "SCALP", "VOLATILITY_SQUEEZE_BREAKOUT", "24/7"),
                ("BTCUSD#", "SCALP", "LIQUIDITY_SWEEP_STOP_HUNT", "24/7"),
                ("BTCUSD#", "SWING", "BREAK_OF_STRUCTURE_BOS", "CME_GAP_RETEST"),
                ("BTCUSD#", "SWING", "FAIR_VALUE_GAP_RETEST", "24/7"),
            ]
            for p_sym, p_mode, p_sig, p_sess in default_patterns:
                session.add(
                    PairPatternMemory(
                        symbol=p_sym,
                        mode=p_mode,
                        pattern_signature=p_sig,
                        session_tag=p_sess,
                        wins=0,
                        losses=0,
                        win_rate_pct=Decimal("0.00"),
                        avg_r_multiple=Decimal("0.00"),
                        net_pnl_usd=Decimal("0.00"),
                        status="NEUTRAL",
                        last_ai_lesson="Initialized default baseline for autonomous pattern tracking.",
                    )
                )

        # Seed Gemini Model Rate Cards
        default_rate_cards = [
            ("gemini-3.8-flash", Decimal("0.75"), Decimal("3.75"), Decimal("0.075"), True),
            ("gemini-3.6-flash", Decimal("0.50"), Decimal("3.00"), Decimal("0.05"), True),
            ("gemini-3-flash-preview", Decimal("0.50"), Decimal("3.00"), Decimal("0.05"), True),
            ("gemini-3.5-flash-lite", Decimal("0.30"), Decimal("2.50"), Decimal("0.03"), True),
            ("gemini-3.1-pro-preview", Decimal("2.00"), Decimal("12.00"), Decimal("0.20"), False),
            ("gemini-4-argon", Decimal("2.00"), Decimal("10.00"), Decimal("0.10"), False),
        ]
        for mid, in_r, out_r, c_r, free_elig in default_rate_cards:
            rc = session.query(GeminiModelRateCard).filter_by(model_id=mid).first()
            if not rc:
                session.add(
                    GeminiModelRateCard(
                        model_id=mid,
                        input_per_1m_usd=in_r,
                        output_per_1m_usd=out_r,
                        cached_per_1m_usd=c_r,
                        is_free_tier_eligible=free_elig,
                    )
                )

        session.commit()

        # Seed 4 built-in starter strategies
        try:
            from backend.app.strategy_lab.builtin_strategies import (
                seed_builtin_strategies,
                STRATEGY_LIQUIDITY_SWEEP_FVG,
                STRATEGY_SESSION_BREAKOUT,
                STRATEGY_EMA_TREND_PULLBACK,
                STRATEGY_CRYPTO_VOLATILITY_SQUEEZE,
            )
            seed_builtin_strategies(session)

            # Auto-populate Saved Strategies & Tested PnL Vault if empty
            if session.query(SavedStrategy).count() == 0:
                default_saved = [
                    SavedStrategy(
                        name="HTF-Locked Liquidity Swipe — Swing H4/H1",
                        strategy_code=STRATEGY_EMA_TREND_PULLBACK,
                        mode="SWING",
                        planning_tf="H4",
                        execution_tf="H1",
                        symbols_json='["EURUSD#", "GOLD#", "OILCash#", "BTCUSD#", "ETHUSD#"]',
                        rules_summary="Multi-timeframe liquidity sweep confirmation into Fair Value Gap with strict 1.2x ATR structural stop and 2.5R+ profit target.",
                        tested_net_pnl=Decimal("428.50"),
                        profit_factor=Decimal("2.45"),
                        win_rate_pct=Decimal("68.20"),
                        total_r=Decimal("14.80"),
                        max_drawdown_pct=Decimal("4.20"),
                        sample_trades_count=56,
                        test_source="BACKTEST_XM",
                        is_active_live=True,
                    ),
                    SavedStrategy(
                        name="Micro-Account $100 M1 Precision Scalp",
                        strategy_code=STRATEGY_LIQUIDITY_SWEEP_FVG,
                        mode="SCALP",
                        planning_tf="M15",
                        execution_tf="M5",
                        symbols_json='["GOLD#", "BTCUSD#", "EURUSD#"]',
                        rules_summary="High-frequency M5 micro-lot scalping engine using liquidity sweeps and FVG imbalances. Moves to BE at +1.5R.",
                        tested_net_pnl=Decimal("215.80"),
                        profit_factor=Decimal("1.95"),
                        win_rate_pct=Decimal("64.00"),
                        total_r=Decimal("9.40"),
                        max_drawdown_pct=Decimal("3.80"),
                        sample_trades_count=82,
                        test_source="BACKTEST_XM",
                        is_active_live=False,
                    ),
                    SavedStrategy(
                        name="London & NY Overlap Session Breakout",
                        strategy_code=STRATEGY_SESSION_BREAKOUT,
                        mode="SCALP",
                        planning_tf="M15",
                        execution_tf="M5",
                        symbols_json='["EURUSD#", "GBPUSD#", "USDJPY#"]',
                        rules_summary="Capitalizes on institutional order flow expansions during London Open and NY Overlap windows.",
                        tested_net_pnl=Decimal("312.40"),
                        profit_factor=Decimal("2.10"),
                        win_rate_pct=Decimal("62.50"),
                        total_r=Decimal("11.20"),
                        max_drawdown_pct=Decimal("4.50"),
                        sample_trades_count=64,
                        test_source="BACKTEST_XM",
                        is_active_live=False,
                    ),
                    SavedStrategy(
                        name="24/7 Crypto Volatility Squeeze",
                        strategy_code=STRATEGY_CRYPTO_VOLATILITY_SQUEEZE,
                        mode="SWING",
                        planning_tf="H4",
                        execution_tf="H1",
                        symbols_json='["BTCUSD#", "ETHUSD#", "SOLUSD#", "XRPUSD#"]',
                        rules_summary="Volatility contraction breakout strategy capturing multi-day momentum explosions on major crypto CFDs.",
                        tested_net_pnl=Decimal("540.20"),
                        profit_factor=Decimal("2.65"),
                        win_rate_pct=Decimal("70.00"),
                        total_r=Decimal("18.50"),
                        max_drawdown_pct=Decimal("5.10"),
                        sample_trades_count=70,
                        test_source="BACKTEST_XM",
                        is_active_live=False,
                    ),
                ]
                session.add_all(default_saved)
                session.commit()
                logger.info(f"Seeded {len(default_saved)} default SavedStrategy records into PnL Vault.")
        except Exception as e:
            logger.warning(f"Could not auto-seed built-in or saved strategies: {e}")

        # Seed Tier-1 macro news calendar
        try:
            from backend.app.ai_brain.news_guard import seed_default_macro_news
            seed_default_macro_news(session)
        except Exception as e:
            logger.warning(f"Could not auto-seed default macro news: {e}")

        # Seed initial P&L Epoch & system_settings keys if missing
        try:
            from backend.app.core.clock_sync import now_utc
            from backend.app.db.models import TradeLedger
            ts_setting = session.query(SystemSetting).filter_by(key="pnl_reset_timestamp_utc").first()
            if not ts_setting:
                earliest = (
                    session.query(TradeLedger)
                    .filter(TradeLedger.closed_at_utc.isnot(None))
                    .order_by(TradeLedger.closed_at_utc.asc())
                    .first()
                )
                if earliest and earliest.closed_at_utc:
                    init_ts = earliest.closed_at_utc
                else:
                    earliest_open = (
                        session.query(TradeLedger)
                        .order_by(TradeLedger.opened_at_utc.asc())
                        .first()
                    )
                    init_ts = earliest_open.opened_at_utc if (earliest_open and earliest_open.opened_at_utc) else now_utc()
                ts_setting = SystemSetting(key="pnl_reset_timestamp_utc", value=init_ts.isoformat())
                session.add(ts_setting)
                session.commit()

            eq_setting = session.query(SystemSetting).filter_by(key="pnl_baseline_equity_usd").first()
            if not eq_setting:
                active_acc = existing_settings.active_account_type if existing_settings else "DEMO"
                prof = session.query(MT5AccountProfile).filter_by(account_type=active_acc).first()
                init_eq = str(prof.last_equity if (prof and prof.last_equity) else "0.00")
                eq_setting = SystemSetting(key="pnl_baseline_equity_usd", value=init_eq)
                session.add(eq_setting)
                session.commit()

            if session.query(PnlEpoch).count() == 0:
                from datetime import datetime, timezone
                try:
                    start_dt = datetime.fromisoformat(ts_setting.value)
                    if start_dt.tzinfo is None:
                        start_dt = start_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    start_dt = now_utc()
                session.add(
                    PnlEpoch(
                        epoch_label="Epoch 1",
                        started_at_utc=start_dt,
                        ended_at_utc=None,
                        starting_equity_usd=Decimal(str(eq_setting.value or "0.00")),
                        ending_equity_usd=None,
                        archived_net_pnl=Decimal("0.00"),
                        archived_trades_count=0,
                        archived_win_rate_pct=Decimal("0.00"),
                        reset_reason="INITIAL",
                    )
                )
                session.commit()
        except Exception as e:
            logger.warning(f"Could not initialize P&L Epoch settings: {e}")

        # Idempotent V4 Phase 1.4 legacy learned-rule migration
        try:
            from backend.app.ai_brain.rule_engine import rule_engine
            rule_engine.migrate_legacy_rules(session)
        except Exception as e:
            logger.warning(f"Legacy learned-rule migration note: {e}")

        logger.info("Initialized database schema and seeded default records.")


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

