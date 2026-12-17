# AIBrain / TP Portal — Read-Only System Audit Checklist

**Audit Date:** 2026-12-15 (22:05 IST / 16:35 UTC) | **Environment:** XM Global MT5 `DEMO` | **Backend:** `127.0.0.1:8000` (`HEALTHY`, `AUTO` mode) | **Frontend:** `localhost:3033`  
**Reference Plans:** `AI_TRADING_SYSTEM_BUILD_PLAN.md`, `PAGE_MAP_AND_MERGE_PLAN.md`

---

## 1. Real Trade Path (Mermaid)

```mermaid
flowchart TD
    A["1. MT5 Feed (Ticks, OHLCV, Specs)"] --> B["2. Scheduler (Session Matrix, News, Cadence)"]
    B -->|Blocked| X1["Skip / Log"]
    B -->|Allowed| C["3. Market Packet (HTF Consensus, M15/M30 Range, S/R, FVG)"]
    C -->|HTF NEUTRAL & not range-extreme| X2["GEMINI_SKIP"]
    C -->|Pass| D["4. Gemini AI Brain (Structured JSON: EXECUTE / WAIT)"]
    D -->|WAIT| X3["gemini_analysis_reports (WAITING)"]
    D -->|EXECUTE / Plan| E["5. Strategy Factory & Radar (Arbiter / Signal Bus)"]
    E --> F["6. M1 Trigger Watcher (60s M1 close, zero LLM)"]
    F --> G["7. Gate Chain (Spread, Naked, RR/Geometry, Lot, HTF, Friday, Rules)"]
    G -->|Fail| X4["Blocked / TradePlan INVALIDATED"]
    G -->|Pass| H["8. Risk Governor & Sizing (calculate_lot_size)"]
    H --> I["9. Per-Symbol Lock & Order Executor (MT5Actor -> MT5)"]
    I --> J["10. PositionManager (10s: BE, 70% Partial, M15 Trail)"]
    J --> K["11. Deal Reconciler -> trade_ledger -> Forensic Learning"]
```

---

## 2. Pipeline Module Audit (12 Modules)

| # | Module | Purpose & Main Files | Input → Output → Next | Current Thresholds / Settings | Status & Evidence | Matches Plan? | Manual Test (1–3 Steps) |
|---|---|---|---|---|---|---|---|
| 1 | **MT5 Data Feed** | Live ticks, OHLCV bars, symbol specs, spread. `backend/app/mt5_bridge/connector.py`, `instruments.py` | MT5 terminal → `SymbolInfo`, `rates`, `spread_points` → Scheduler & MarketPacket | `DEMO` profile; 14 `#` symbols; `BTCUSD#` spread cap `6000` pts (`default 2500`) | **WORKING** (`/api/health`: `mt5_bridge.is_connected=true`, `active_profile=DEMO`) | **YES** | 1. `GET /api/health` (auth). 2. Verify `mt5_bridge.is_connected: true`. |
| 2 | **Scheduler / Scan Loop** | Scans active pairs on cadence; enforces Session Matrix & News Guard. `backend/app/ai_brain/scheduler.py`, `news_guard.py` | `trading_pair_bots` + UTC clock → eligible pairs → MarketPacket | `BRENTCash#` disabled by default; Tier-1 news blackout `±60m`; post-NY rollover blocks | **WORKING** (Logs `21:50:33`: skipped `BRENTCash#`, `EURUSD#`, `GOLD#`, `SILVER#`, `OILCash#`, `AUDUSD#`, `GBPJPY#`, `GBPUSD#`, `USDCAD#`, `USDJPY#`) | **YES** | 1. Tail backend log at `HH:00`/`HH:15`. 2. Confirm `Session Matrix skipped` lines. |
| 3 | **Market Analysis** | Computes HTF bias (`H4/H2/H1`), M15/M30 dealing range %, FVG, S/R, ATR. `swing_structure_engine.py`, `market_packet.py` | Multi-TF OHLCV → `MarketPacket` JSON → Gemini / Arbiter | `SWING_H1_ATR_SL_FLOOR_MULT = 1.0`; `1.2x M15 ATR` noise floor; 50%/75% range rules | **WORKING** (`gemini_analysis_reports` #4470–4474 contain full `raw_snapshot_json` packets) | **YES** | 1. Inspect `raw_snapshot_json` in `gemini_analysis_reports`. 2. Verify `range_pct` & `htf_consensus`. |
| 4 | **Gemini AI Brain** | Produces structured JSON `EXECUTE`/`WAIT` + `TradePlan`. `gemini_supervisor.py` | `MarketPacket` → `decision`, `wait_gate`, `TradePlan` → `trade_plans` / M1 Watcher | Skips `HTF NEUTRAL` unless range extreme; `max_tp_usd_per_lot` caps | **WORKING** (`HEALTH`: `skipped_neutral_htf=13`; 50/50 recent reports `WAIT` with gate reasons) | **NO** (Added `GEMINI_SKIP` on neutral HTF + strict 50%/75% range-fade gates) | 1. Query `gemini_analysis_reports` `ORDER BY id DESC LIMIT 10`. 2. Check `decision` & `wait_gate`. |
| 5 | **Strategy Factory & Radar** | Generates/validates DSL strategies, promotes to live radar & Arbiter. `strategy_factory/`, `strategy_arbiter.py` | OHLCV + DSL → `combinations` / `SignalBus` → Gate Chain | `SWING_TARGET` lookback `20`; `scalp_swing_policy`; `strategy_conflicts` audit | **PARTIAL** (Factory runs, but live radar rarely triggers; last sandbox trade `id=52` on `2026-12-11`) | **NO** (V4 added `StrategyArbiter` + `SignalBus` + DSL normalization) | 1. Check `combinations` & `strategy_conflicts` tables. 2. Run `test_dsl_validator_normalization.py`. |
| 6 | **M1 Entry Watcher** | Deterministic 60s M1 close trigger watcher (zero LLM). `m1_trigger_watcher.py` | `trade_plans` (`ARMED`) + M1 bars → trigger event → Gate Chain | 60s M1 close cadence; `ttl_minutes=120` | **WORKING** (Startup log: `M1 Trigger Watcher started`; `trade_plans` #69 `BTCUSD#` armed `11:00:12`, invalidated `NO_VALID_M15_TARGET`) | **YES** | 1. Check `trade_plans` for `ARMED`/`TRIGGERED`/`INVALIDATED`. |
| 7 | **Gate Chain** | Deterministic pre-trade filter chain. `gate_chain.py` | Signal + MarketPacket → `GateResult(allowed, gate_name)` → Risk/Executor | Spread cap, Naked SL/TP, RR/Geometry, Lot, HTF counter-trend, Friday gap, `LIVE` learned rules | **WORKING** (Blocked `BTCUSD#` #4452/#4454 at `GATE_4_FRICTION_CORRELATION`, `ETHUSD#` #4442 at `GATE_5_RR_GEOMETRY`) | **NO** (Consolidated into single `gate_chain.py` in V4 Phase 1) | 1. Run `pytest` on `gate_chain`. 2. Inspect `gate_result_json` in `trade_ledger`. |
| 8 | **Friction Caps, R:R, M15 Targets** | Spread-to-SL %, min R:R, M15 swing targets. `core/friction_caps.py`, `swing_structure_engine.py`, `trade_rules.py` | `symbol`, `sl_dist`, `spread` → `valid_target`, `tp1`, `tp2` → Gate Chain | `GOLD#` `(15%,6%)`, `BTCUSD#` `(18%,15%)`, `ETHUSD#`/`SOLUSD#`/`XRPUSD#` `(25%,22%)`, `EURUSD#` `(22%,18%)` | **WORKING** (`BTCUSD#` 4000pt spread = `14.14%` of SL flagged; `trade_plans` #69 invalidated `NO_VALID_M15_TARGET`) | **NO** (Added per-symbol `friction_caps.py` + `SWING_H1_ATR_SL_FLOOR_MULT=1.0`) | 1. Read `friction_caps.py`. 2. Check `candidates_json` in `trade_plans`. |
| 9 | **Risk Governor & Sizing** | Lot sizing, daily/weekly drawdown breakers, kill switch. `risk_engine.py`, `risk_governor.py`, `account_state.py` | Equity + SL dist → `lots` / halt flag → Executor | `DEMO` baseline equity `1622.64`; `pause_until_utc=None`; `daily_halt_until_utc=None` | **PARTIAL** (`risk_governor_state` clear, but startup log warned: `equity reading unreliable (SOURCE_DB_PROFILE)`) | **YES** | 1. Query `risk_governor_state`. 2. Check startup log for `[RISK GOVERNOR]`. |
| 10 | **Lock, Executor, MT5, Heartbeat** | Per-symbol `asyncio.Lock`, idempotency, MT5 dispatch, EA heartbeat. `order_executor.py`, `mt5_actor.py`, `watchdog.py`, `PairChartBot.mq5` | Approved order → MT5 `order_send` + `python_heartbeat.json` → `trade_ledger` | Magic `1001` (SCALP) / `2001` (SWING); `PROTECT_ONLY` EA mode; `idempotency_key` | **WORKING** (`python_heartbeat.json` updated `21:51:18`; no orders sent recently due to upstream `WAIT`s) | **YES** | 1. Check `python_heartbeat.json` timestamp in `MQL5/Files`. 2. Verify `idempotency_key` in `trade_ledger`. |
| 11 | **Position Manager** | Deterministic BE, 70% partial at TP1, M15 runner trail. `position_manager.py` | Open MT5 positions → modify SL / partial close → Reconciler | 10s cadence; 4-tier HWM; 70% partial at TP1 | **WORKING** (Startup log: `10s cadence`; `trade_ledger` #54 closed `TRAIL_SL`, #52/#53 `ADVERSE_STRUCTURE_CUT`) | **YES** | 1. Check `trade_ledger` `exit_reason` values. |
| 12 | **Reconciler & Learning** | Syncs MT5 deals, computes PnL, runs autopsies & nightly learning. `deal_reconciler.py`, `forensic_learner.py`, `learning/nightly_job.py` | MT5 deals → `trade_ledger` → `trade_autopsies` → `learned_pair_rules` | 18-category taxonomy; `CANDIDATE -> SHADOW -> LIVE`; `[0.25, 1.0]` adaptive risk | **WORKING** (`Deal reconciler` & `Nightly Learning Engine` active; `trade_ledger` #52–54 reconciled) | **NO** (Expanded to V4 Phase 3 `learning/` package) | 1. Query `trade_ledger` & `learned_pair_rules`. |

---

## 3. "Why No Trade" Table (Last 50 Scans: `gemini_analysis_reports` #4425–#4474)

**Summary:** `0 / 50` `EXECUTE` decisions (`50 / 50` `WAIT`).  
**Gate Breakdown:** `GATE_2_MTF_STRUCTURE` (**30**), `GATE_1_REGIME_SESSION` (**16**), `GATE_4_FRICTION_CORRELATION` (**2**), `GATE_3_CANDLE_ORDERFLOW` (**1**), `GATE_5_RR_GEOMETRY` (**1**).

| ID | UTC Time | Symbol | Mode | Verdict | Blocking Gate | Observed Value vs Threshold / Reason |
|---|---|---|---|---|---|---|
| 4474 | 13:05:45 | XRPUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | H4/H2 bearish vs M15 bullish conflict + low liquidity chop |
| 4473 | 13:05:30 | USDJPY# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `100.0%` vs `<=75%` buy cap |
| 4472 | 13:05:07 | USDCAD# | WAIT | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `63.3%` (Premium) vs `<=50%` discount buy rule |
| 4471 | 13:04:50 | SOLUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `80.8%` vs `<=75%` buy cap |
| 4470 | 13:04:36 | SILVER# | SCALP | WAIT | `GATE_2_MTF_STRUCTURE` | M30 range `93.7%` extreme vs M15 bullish MSS |
| 4469 | 13:04:14 | OILCash# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/M5 low-directional chop, flat overlapping EMAs |
| 4468 | 13:04:02 | GOLD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `79.9%` vs `<=75%` buy cap |
| 4467 | 13:03:49 | GBPUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `36.4%` (Discount) vs `>=50%` premium sell rule |
| 4466 | 13:03:29 | GBPJPY# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 chop at `79.1%` range conflicting with HTF |
| 4465 | 13:03:10 | EURUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `43.4%` (Discount) vs `>=50%` premium sell rule |
| 4464 | 13:02:45 | ETHUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15 sideways chop, entangled EMA21/EMA50 |
| 4463 | 13:02:23 | BTCUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `88.6%` vs `<=75%` buy cap |
| 4462 | 13:02:00 | BRENTCash# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/M5 low-liquidity consolidation/chop |
| 4461 | 13:01:43 | AUDUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `18.5%` (deep discount) vs `>=50%` sell rule |
| 4460 | 13:00:59 | EURUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `43.0%` (Discount) vs `>=50%` sell rule |
| 4459 | 13:00:54 | USDCAD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `72.8%` (Premium) vs `<=50%` buy rule |
| 4458 | 13:00:52 | USDJPY# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `96.9%` vs `<=75%` buy cap |
| 4457 | 13:00:49 | OILCash# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/M5 choppy consolidation |
| 4456 | 13:00:46 | AUDUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `18.5%` (deep discount) vs `>=50%` sell rule |
| 4455 | 13:00:44 | ETHUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/M1 compressed chop & volatility squeeze |
| 4454 | 13:00:20 | BTCUSD# | SWING | WAIT | `GATE_4_FRICTION_CORRELATION` | Spread `4000` pts = `14.14%` of SL (above SWING cap) |
| 4453 | 12:45:48 | ETHUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/H1 choppy structure; ADR exhaustion `70.9%` |
| 4452 | 12:45:45 | BTCUSD# | SWING | WAIT | `GATE_4_FRICTION_CORRELATION` | Spread `4000` pts (`$40`) = `13.63%` of SL |
| 4451 | 12:45:44 | AUDUSD# | SCALP | WAIT | `GATE_2_MTF_STRUCTURE` | Range `27.2%` (Discount) vs `>=50%` sell rule |
| 4450 | 12:45:42 | OILCash# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `53.9%` equilibrium + conflicting LTF bullish impulse |
| 4449 | 12:45:40 | USDCAD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `66.7%` (Premium) vs `<=50%` buy rule |
| 4448 | 12:45:40 | SOLUSD# | SCALP | WAIT | `GATE_2_MTF_STRUCTURE` | Range `86.7%` vs `<=75%` buy cap |
| 4447 | 12:45:38 | SILVER# | SWING | WAIT | `GATE_3_CANDLE_ORDERFLOW` | No bearish displacement on M5/M15; H1 bullish engulfing |
| 4446 | 12:45:38 | USDJPY# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `79.3%` vs `<=75%` buy cap |
| 4445 | 12:45:37 | EURUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/M5 CHOP regime; H1 volatility squeeze |
| 4444 | 12:45:37 | XRPUSD# | SCALP | WAIT | `GATE_2_MTF_STRUCTURE` | Range `86.0%` vs `<=75%` buy cap |
| 4443 | 12:30:46 | AUDUSD# | SCALP | WAIT | `GATE_2_MTF_STRUCTURE` | M30 range `19.3%` vs `>=50%` sell rule |
| 4442 | 12:30:41 | ETHUSD# | SWING | WAIT | `GATE_5_RR_GEOMETRY` | M15 SL (~60 pts) yields `0.19` R:R |
| 4441 | 12:30:40 | USDCAD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `92.9%` vs `<=50%` buy rule |
| 4440 | 12:30:38 | EURUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `43.9%` (Discount) vs `>=50%` sell rule |
| 4439 | 12:30:35 | OILCash# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `34.9%` (Discount) vs `>=50%` sell rule |
| 4438 | 12:30:33 | USDJPY# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `85.7%` vs `<=50%` buy rule |
| 4437 | 12:30:27 | XRPUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15 low-liquidity consolidation + LTF conflict |
| 4436 | 12:30:27 | SOLUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15 `LOW_LIQUIDITY_CHOP` |
| 4435 | 12:30:27 | BTCUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/H1 choppy compression |
| 4434 | 12:24:26 | XRPUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15 low-liquidity chop |
| 4433 | 12:24:12 | USDJPY# | SCALP | WAIT | `GATE_2_MTF_STRUCTURE` | Range `98.6%` vs `<=75%` buy cap |
| 4432 | 12:23:52 | USDCAD# | SCALP | WAIT | `GATE_2_MTF_STRUCTURE` | Range `100.0%` vs `<=50%` buy rule |
| 4431 | 12:23:34 | SOLUSD# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15/H1 choppy consolidation |
| 4430 | 12:23:22 | SILVER# | SWING | WAIT | `GATE_1_REGIME_SESSION` | Off-hours rollover liquidity + M15 squeeze |
| 4429 | 12:23:12 | OILCash# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | Range `36.2%` (Discount) vs `>=50%` sell rule |
| 4428 | 12:22:55 | GOLD# | SCALP | WAIT | `GATE_1_REGIME_SESSION` | Off-hours rollover chop + HTF conflict |
| 4427 | 12:22:30 | GBPUSD# | SCALP | WAIT | `GATE_1_REGIME_SESSION` | `OFF_HOURS_ROLLOVER` + learned rule block |
| 4426 | 12:22:09 | GBPJPY# | SWING | WAIT | `GATE_1_REGIME_SESSION` | M15 low-liquidity chop (off-hours) |
| 4425 | 12:21:56 | EURUSD# | SWING | WAIT | `GATE_2_MTF_STRUCTURE` | M15 range `20.5%` vs `>=50%` sell rule |

---

## 4. Conflicts Between Modules

| Area | Module A | Module B | Conflict |
|---|---|---|---|
| **Spread Cap % of SL** | `core/friction_caps.py` (`BTCUSD#` SWING `15%`, `GOLD#` SWING `6%`) | `LEGACY_SPREAD_CAP_PCT` (`15%`/`6%`) & Gemini prompt text | Gemini rejects `BTCUSD#` at `13.63%`–`14.14%` in `GATE_4` even though `SPREAD_CAP_PCT_OF_SL["BTCUSD#"]` SWING is `15.0%`. |
| **Equity Source** | `risk_governor.py` (reads live MT5 equity) | `account_state.py` (`DB_PROFILE` fallback `1622.64`) | On boot, `risk_governor` skips drawdown kill switches because equity source is `DB_PROFILE` (`unreliable`). |
| **Session Blocking** | `scheduler.py` Session Matrix (blocks SCALP at `16:20 UTC` rollover) | Gemini `GATE_1_REGIME_SESSION` | Scheduler still sends SWING scans during off-hours rollover, which Gemini then rejects as `OFF_HOURS_ROLLOVER` chop. |

---

## 5. Drift From Reference Plan

1. **Aggressive 50% / 75% Dealing-Range Rule in Gemini**: Accounts for **60% (30/50)** of all `WAIT`s—rejecting trend continuations whenever price is >50% (for buys) or <50% (for sells), even in strong `TRENDING_EXPANSION`.
2. **`GEMINI_SKIP` on Neutral HTF**: Added to save LLM calls, bypassing Gemini whenever `H4/H2/H1` consensus is `NEUTRAL` and price is not at a range extreme.
3. **V4 Consolidations (`gate_chain.py`, `strategy_arbiter.py`, `learning/`)**: Replaced earlier scattered gate/learning logic with unified modules not yet reflected in `AI_TRADING_SYSTEM_BUILD_PLAN.md`.

---

## 6. Top 10 Fixes (Ranked by Impact on Getting Trades Executed)

1. **Relax Gemini `GATE_2_MTF_STRUCTURE` 50% Equilibrium Rule in `TRENDING_EXPANSION`**: Allow trend-continuation entries up to `70%` (buys) / down to `30%` (sells) when `H4/H1` are aligned, instead of blocking 60% of scans.
2. **Sync Gemini `GATE_4` Spread-to-SL Cap with `core/friction_caps.py`**: Pass the exact per-symbol `(SCALP, SWING)` cap into the prompt so `BTCUSD#` at `13.6%`–`14.1%` isn't rejected against a `15.0%` cap.
3. **Fix `risk_governor` Boot Equity Hydration**: Ensure `mt5_bridge` equity is queried *before* `risk_governor` runs its initial check so drawdown breakers aren't skipped with `SOURCE_DB_PROFILE`.
4. **Skip SWING Scans During `OFF_HOURS_ROLLOVER` in `scheduler.py`**: Avoid wasting Gemini calls on `GATE_1_REGIME_SESSION` rollover chop.
5. **Fix `NO_VALID_M15_TARGET` Fallback for `trade_plans`**: When M15 swing targets are missing (e.g., `trade_plans` #69), fall back to `H1` structure or `FIXED_R` instead of invalidating armed plans.
6. **Cache `ETHUSD#` `H1` OHLCV Locally**: Enables experimental crypto strategy backtesting (`09_ethusd_h1_trend_rsi_pullback.py` currently has no cached data).
7. **Review `GATE_5_RR_GEOMETRY` M15 SL Floor on `ETHUSD#`**: `0.19` R:R (#4442) indicates M15 structural SL is too wide relative to nearby TP1; allow `H1` target scaling.
8. **Enable `SANDBOX_STRATEGY` → `SignalBus` Execution**: No sandbox strategy has executed since `2026-12-11` (#52); audit why promoted combinations aren't firing on live radar.
9. **Add `pytest` Coverage for `risk_governor` Live Equity Hydration**: Prevent silent `SOURCE_DB_PROFILE` fallback in production.
10. **Align `AI_TRADING_SYSTEM_BUILD_PLAN.md` with V4 Modules**: Document `gate_chain.py`, `strategy_arbiter.py`, and `learning/` as the canonical architecture.
