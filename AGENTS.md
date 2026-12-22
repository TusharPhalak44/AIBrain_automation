# AIBrain V4 — Architecture & Engineering Invariants (`AGENTS.md`)

AIBrain V3 (**TP Portal**) is an institutional-grade, multi-asset automated trading, strategy testing, and forensic learning platform built exclusively for **XM Global MetaTrader 5** (`GOLD#`, `SILVER#`, `OILCash#`, Forex majors, `BTCUSD#`, `ETHUSD#`, `SOLUSD#`, `XRPUSD#`). Strictly zero Indian/US equity or equity F&O feeds.

---

## End-to-End V3 Flow

```mermaid
flowchart LR
    HTF["HTF Bias Consensus (H4 / H2 / H1)"] --> M15["M15 Swing Structure & Targets"]
    M15 --> Plan["Stage A: Gemini TradePlan (Cached / Neutral-Skipped)"]
    Plan --> M1["Stage B: Deterministic M1 Trigger Watcher (Zero LLM)"]
    M1 --> Gates["Deterministic Gate Chain (Session, News, Spread, RR, Risk, Learned Rules, HTF, Friday Gap)"]
    Gates --> Exec["MT5 Actor / Isolated PAPER Mode + Per-Trade Audit Trail"]
    Exec --> PM["PositionManager (4-Tier HWM, 70% Partial, M15 Runner Trail)"]
    PM --> Forensics["Leak-Free Trade Autopsies (18-Category Mistake Taxonomy)"]
    Forensics --> Shadow["Whitelisted Rule Shadow Validation (Live + Backtest + OOS)"]
    Shadow --> Rules["LIVE Learned Rules (Enforced in Live Gates & PIPELINE_REPLAY)"]
    Rules --> Gates
```

---

## Non-Negotiable Safety Invariants

1. **Deterministic Tick Execution Ownership:** Gemini NEVER manages tick-level entries, break-even shifts, partial closes, or trailing stops. It only produces structured JSON `TradePlan`s and forensic mistake classifications. Deterministic Python ([position_manager.py](backend/app/ai_brain/position_manager.py)) owns BE/partial/runner management; [PairChartBot.mq5](mt5_ea/PairChartBot.mq5) defaults to `InpManagementMode = PROTECT_ONLY` (zero-naked SL enforcement + daily drawdown breaker only; `FULL` is opt-in legacy mode).
2. **Zero-Naked-Trade Hard Lock:** No order may be dispatched without valid hard `sl`, `tp1`, and `tp2` geometry (`BUY`: `sl < entry < tp1 <= tp2`; `SELL`: `sl > entry > tp1 >= tp2`).
3. **Structured JSON AI & Process-Isolated AST Sandbox:** Gemini outputs structured JSON only and never injects executable code. User-pasted Python strategies execute exclusively through [sandbox.py](backend/app/strategy_lab/sandbox.py) (AST security validation + hardened denylist + `multiprocessing` `spawn` worker pool with hard kill timeout, single-threaded BLAS, and OS memory cap).
4. **Dual-Mode Per-Chart Magic Isolation:** Scalp magic = `1001`, Swing magic = `2001`.
5. **Zero Synthetic or Random Candles:** Charts, backtests, and AI market packets strictly use live XM Global MT5 bars, local cached MT5 history, or validated uploaded OHLCV datasets. Data integrity validation refuses gaps/duplicates/bad OHLCV before backtesting.
6. **Persistent Risk & Gate Chain:** Every guard in `scheduler.validate_and_dispatch` / `execute_pair_scan` remains active: session matrix, 1-position lock, daily drawdown circuit breaker, cooldown, re-entry guard (fresh H1 break of structure after a loss, max 2 losses per pair per day), correlation cluster caps, geometry/RR gate, spread filter, deterministic `LIVE` learned-rule filter, HTF counter-trend lock, and Friday gap guard.
7. **Secrets & Auth Hygiene:** Never print, log, or commit secrets or `.env` values. All `/api/*` routes (except open `/api/health`) and `/ws/live` require `Authorization: Bearer <API_AUTH_TOKEN>` (stored strictly in frontend memory, never `localStorage`). CORS uses explicit `CORS_ORIGINS` (no wildcard with credentials).
8. **Settings-Only MT5 Credentials & Real LIVE Confirmation:** MT5 connects strictly with credentials configured in Settings (`MT5AccountProfile` in MySQL). Switching to `LIVE` requires a server-issued 60-second single-use challenge (`POST /api/accounts/live-challenge`) where the operator types `LIVE <CODE>`.
9. **Offline MT5 Isolation & Execution Modes:** Modes `AUTO`, `COPILOT` (staged `PLANNED` setups with expiry + `/approve`/`/reject`), `MONITOR`, and `HALTED` are preserved across restarts without boot-time rewrites. When MT5 is offline, live orders abort (`MT5_OFFLINE`) unless `paper_trading_enabled` is explicitly enabled, which records isolated `PAPER` rows excluded from live PnL, live risk caps, and live executed Telegram alerts.
10. **Single Source of Truth for Lot Sizing:** All order sizing calls `risk_engine.calculate_lot_size` with live MT5 symbol specs (configurable micro-account rules and USD risk cap).

---

## Core V3 Subsystems

- **Phase 0 — Security, Auth & Sandbox Hardening:** [auth.py](backend/app/core/auth.py), [connector.py](backend/app/mt5_bridge/connector.py), [risk_engine.py](backend/app/core/risk_engine.py), [sandbox.py](backend/app/strategy_lab/sandbox.py), [PairChartBot.mq5](mt5_ea/PairChartBot.mq5).
- **Phase 1 — Multi-Timeframe Engine (`H4/H2/H1 -> M15 -> M1`):** [swing_structure_engine.py](backend/app/ai_brain/swing_structure_engine.py), [m1_trigger_watcher.py](backend/app/ai_brain/m1_trigger_watcher.py), [gemini_supervisor.py](backend/app/ai_brain/gemini_supervisor.py), [position_manager.py](backend/app/ai_brain/position_manager.py).
- **Phase 2 — Streamlined Workspace:** Gemini usage/billing analytics UI & endpoints removed (legacy tables retained untouched); nav slot repurposed for Strategy Lab & AI Learning.
- **Phase 3 — Unified Backtesting Engine:** [backtester.py](backend/app/strategy_lab/backtester.py), [xm_fee_model.py](backend/app/strategy_lab/xm_fee_model.py), [ohlcv_cache.py](backend/app/strategy_lab/ohlcv_cache.py) — `PIPELINE_REPLAY` with exact live gate/exit parity, 4 combine modes (`STRATEGY_ONLY`, `AI_RULES_ONLY`, `STRATEGY_AS_TRIGGER`, `STRATEGY_AS_FILTER`), walk-forward 70/30 OOS split, parameter sweep overfitting detection, and optional cost-capped cached Gemini replay.
- **Phase 4 — Forensic Learning Engine:** [forensic_learner.py](backend/app/ai_brain/forensic_learner.py) — leak-free pre-entry vs post-entry trade autopsies (`trade_autopsies`), 18-category mistake taxonomy, strictly whitelisted JSON rule DSL, shadow validation across live + backtest + OOS before auto-promotion (`CANDIDATE -> LIVE`), and deterministic enforcement in both live gates and `PIPELINE_REPLAY`.
- **Phase 5 — Mobile-First Responsive PWA:** [MOBILE.md](MOBILE.md), `frontend/public/manifest.webmanifest`, `frontend/public/sw.js` (static assets only, strict `/api/*` & `/ws/*` bypass).
- **V4 Phase 1 — Single-Source-of-Truth Consolidation (`docs/OVERLAP_AUDIT.md`):** [gate_chain.py](backend/app/ai_brain/gate_chain.py), [order_executor.py](backend/app/mt5_bridge/order_executor.py), [rule_engine.py](backend/app/ai_brain/rule_engine.py), [account_state.py](backend/app/core/account_state.py) (zero invented `1000.0` balances).
- **V4 Phase 2 — Strategy Arbiter, Concurrency & Portfolio Overlap:** [strategy_arbiter.py](backend/app/ai_brain/strategy_arbiter.py), [portfolio_risk.py](backend/app/ai_brain/portfolio_risk.py) — Signal Bus, fixed M15 Target/SL precedence, cross-bar dedupe, opposite-direction conflict audit (`strategy_conflicts`), `scalp_swing_policy`, `SUPERSEDED` plans, per-symbol `asyncio.Lock` + unique `idempotency_key`, net FX currency exposure & open risk R/USD caps, and per-strategy trade attribution API.
- **V4 Phase 3 — Statistically Honest Learning Engine (`docs/LEARNING_ENGINE.md`):** `backend/app/ai_brain/learning/` (`feature_store.py`, `counterfactual_simulator.py`, `pattern_miner.py`, `hypothesis_advisor.py`, `lifecycle_manager.py`, `scorecard_engine.py`, `param_optimizer.py`, `lessons_memory.py`, `nightly_job.py`) & `/api/learning/*` — versioned `trade_features`, counterfactual exit parity, chronological embargo split + bootstrap 95% CI + BH FDR, `CANDIDATE -> SHADOW -> LIVE -> DEPRECATED` + over-filtering/contradiction rails, `[0.25, 1.0]` adaptive risk, `live_edge_gate`, walk-forward `param_sets`, and token-budgeted lessons + nearest-neighbor few-shot retrieval.
- **V4 Phase 4 — Carry-Over Controls:** Configurable `sl_mode_scalp`/`sl_mode_swing` (`M15_STRUCTURE` default, `M5_ATR`, `M1_SWEEP`), Windows Job Object + `psapi` sandbox memory watchdog, minimal unauthenticated vs detailed authenticated `/api/health`, opt-in `sessionStorage`-only token UX, and idempotent learning-table indexes.
- **Breakout-Retest Strategy Lab (`docs/BREAKOUT_RETEST_LAB.md`):** [breakout_retest.py](backend/app/strategy_factory/breakout_retest.py) — `research_focus = BREAKOUT_RETEST` makes every research cycle write one standalone breakout-retest strategy (`BREAKOUT_RETEST` trigger, swing-by-swing `SWING_LADDER` targets, own confirmation style), never mixed with the base setups. Lab trades store their backtested exits on `trade_ledger` (`targets_json`, `targets_hit`, `exit_profile_json`, `signal_tf`) and `PositionManager` manages them with those. Strategies that pass every factory gate start on DEMO by themselves (`auto_demo_enabled`); LIVE stages always stay manual.
- **Invariants Ledger:** All 19 invariants are mapped to protecting pytest tests in [docs/INVARIANTS.md](docs/INVARIANTS.md).

---

## Database & Migration Rules

- Database: XAMPP MySQL (`xm_trading_v2` for runtime, isolated `xm_trading_v2_test` for `pytest`).
- Migrations live in [session.py](backend/app/db/session.py) using idempotent `ALTER TABLE ... ADD COLUMN` checks. Never drop existing tables or user data automatically.
