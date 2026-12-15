# AIBrain V4 — Phase 1 Parity & Final Before/After Backtest Comparison (`docs/V4_PARITY_AND_COMPARISON.md`)

- **Baseline Reference:** `docs/BASELINE_BACKTEST.md` & `docs/baseline_backtest_snapshot.json` (Phase 0.4)
- **Window:** `2026-09-08T00:00:00Z` to `2026-12-08T00:00:00Z` (3 months, real XM Global MT5 cached `H1` + closed `M15`/`H1`/`H2`/`H4`/`D1` bars)
- **Default Config:** `PIPELINE_REPLAY`, `sl_mode = M15_STRUCTURE` (default unchanged), `learned_rules = False`, `news_blackout = False`, `use_gemini_replay = False`

---

## 1. Phase 0 Baseline vs Phase 1 Refactor vs Final V4 (Default `M15_STRUCTURE`)

Every single metric (`total_trades`, `win_trades`, `loss_trades`, `win_rate_pct`, `profit_factor`, `net_r`, `expectancy_r`, `net_pnl_usd`, `max_dd_pct`, `gate_rejections`, and every individual trade record) matched **100% identically (bit-for-bit)** across all 12 `(symbol, combine_mode)` scenarios in both **Gate 1** and **Final Phase 5 V4**:

| Symbol | Combine Mode | Phase 0 Baseline (Trades / Net R / PF / WR / DD) | Phase 1 SSOT Refactor | Final V4 (Phases 1–4 Default) | Diff / Reason |
|--------|--------------|--------------------------------------------------|-----------------------|-------------------------------|---------------|
| `GOLD#` | `STRATEGY_ONLY` | 47 / +1.67R / 0.92 / 59.6% / 96.24% | **EXACT MATCH** | **EXACT MATCH** | `0` diff — SSOT refactor preserved exact parity |
| `GOLD#` | `AI_RULES_ONLY` | 1 / +0.45R / 99.00 / 100.0% / 0.00% | **EXACT MATCH** | **EXACT MATCH** | `0` diff — default `sl_mode=M15_STRUCTURE` unchanged |
| `GOLD#` | `STRATEGY_AS_TRIGGER` | 1 / -1.00R / 0.00 / 0.0% / 42.01% | **EXACT MATCH** | **EXACT MATCH** | `0` diff — `GateChain` reproduces exact live-gate parity |
| `GOLD#` | `STRATEGY_AS_FILTER` | 0 / +0.00R / 0.00 / 0.0% / 0.00% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `EURUSD#` | `STRATEGY_ONLY` | 91 / +5.31R / 0.90 / 59.3% / 41.06% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `EURUSD#` | `AI_RULES_ONLY` | 0 / +0.00R / 0.00 / 0.0% / 0.00% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `EURUSD#` | `STRATEGY_AS_TRIGGER` | 29 / +3.08R / 0.99 / 62.1% / 14.96% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `EURUSD#` | `STRATEGY_AS_FILTER` | 0 / +0.00R / 0.00 / 0.0% / 0.00% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `BTCUSD#` | `STRATEGY_ONLY` | 40 / +14.50R / 2.45 / 55.0% / 99.95% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `BTCUSD#` | `AI_RULES_ONLY` | 0 / +0.00R / 0.00 / 0.0% / 0.00% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `BTCUSD#` | `STRATEGY_AS_TRIGGER` | 25 / +2.07R / 1.38 / 48.0% / 94.57% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |
| `BTCUSD#` | `STRATEGY_AS_FILTER` | 0 / +0.00R / 0.00 / 0.0% / 0.00% | **EXACT MATCH** | **EXACT MATCH** | `0` diff |

---

## 2. Explicit Opt-In Behavioral Changes Introduced in Phases 2–4

While default deterministic single-symbol replay keeps **100% parity**, V4 introduces explicit opt-in / live-runtime improvements that intentionally change behavior in specific scenarios:

1. **Plan Dispatch `adr_used_pct` / `dealing_range_pct` Fix (Phase 1.2):** `scheduler.validate_and_dispatch_plan` previously hardcoded `0.0` / `50.0` instead of reading `plan.candidates_json` + `target_meta`. Live M1 trigger dispatch now evaluates learned rules on the real pre-entry ADR/dealing-range values.
2. **Zero Invented Equity Fallbacks (Phase 1.5):** Removed all remaining `1000.0` / `10000.0` / `50000.0` balance fallbacks. Unknown or stale account equity now explicitly refuses to trade (`AccountStateService`).
3. **Multi-Strategy Arbitration & Concurrency Control (Phase 2):**
   - Multiple simultaneous candidates on one symbol pass through `StrategyArbiter` (consecutive-bar dedupe, opposite-direction conflict resolution with `strategy_conflicts` audit, `scalp_swing_policy`, `SUPERSEDED` ARMED plans, fixed M15 Target/SL precedence).
   - Per-symbol `asyncio.Lock` + unique `TradeLedger.idempotency_key` eliminate TOCTOU concurrent double-dispatch.
   - Net FX currency exposure (`max_net_currency_exposure`) and open portfolio risk R/USD caps reject stacked exposure.
4. **Learning Engine & Live Edge Gate (Phase 3):**
   - `live_edge_gate` (default ON) blocks `LIVE AUTO` execution until overall rolling expectancy lower 95% CI > 0 (`n >= 20`) or an explicit typed override (`OVERRIDE EDGE GATE`) is active (`DEMO`/`PAPER`/`COPILOT`/`MONITOR` unaffected).
   - Bounded adaptive risk multiplier (`[0.25, 1.00]`) scales down or pauses cells with negative rolling expectancy CI.
   - `SHADOW` rules require `>= 20` resolved counterfactuals with positive 95% CI lower bound before promoting to `LIVE`, and the `> 60%` over-filtering rail automatically reverts the newest `LIVE` rule on a pair back to `SHADOW`.
5. **Opt-In Stop-Loss Modes (`M5_ATR`, `M1_SWEEP`) (Phase 4.1 & 4.2):**
   - See `docs/SL_MODE_COMPARISON.md` and `docs/GATE_REJECTIONS_REPORT.md` for full empirical data across `GOLD#`, `EURUSD#`, and `BTCUSD#`: switching from `M15_STRUCTURE` to `M5_ATR` or `M1_SWEEP` reduces `M15_NO_VALID_TARGET` rejections (`GOLD#`: 662 → 632 → 463; `EURUSD#`: 846 → 826 → 775; `BTCUSD#`: 1011 → 987 → 877) while keeping `M15_STRUCTURE` as the untouched default.
