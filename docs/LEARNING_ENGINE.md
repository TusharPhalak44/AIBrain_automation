# AIBrain V4 — Statistically Honest Learning Engine (`docs/LEARNING_ENGINE.md`)

> **Core Honesty Principle:** No trading software can guarantee profit. AIBrain V4 never claims or labels a strategy as "profitable." Instead, it **measures rolling expectancy in R with 95% confidence intervals**, retains only rules and parameters that pass out-of-sample multiple-testing controls, shrinks or pauses cells that lack edge, and keeps every rule, parameter set, and risk adjustment reversible.

---

## 1. What "Learning" Means Here (and What It Does NOT Mean)

- **Gemini is NOT fine-tuned or trained by this application.**
- Learning in AIBrain V4 consists of three concrete, inspectable mechanisms:
  1. **Deterministic Statistical Learning** (`backend/app/ai_brain/learning/`): mines pre-entry feature patterns over stored taken trades AND counterfactual blocked setups, validates them chronologically out-of-sample with bootstrap confidence intervals and Benjamini-Hochberg FDR, and promotes rules through `CANDIDATE -> SHADOW -> LIVE -> DEPRECATED`.
  2. **Validated Lessons Memory** (`validated_lessons`): injects at most `K = 8` token-budgeted active lessons (each backed by a validated rule and expiring when decayed) into the Gemini Stage A prompt.
  3. **Few-Shot Nearest-Neighbor Retrieval**: retrieves up to `3` similar past closed trades (by standardized distance on pre-entry numeric/categorical features) along with their outcomes as context for Gemini.
- **Authority Boundary:** Gemini may explain findings and propose candidate hypotheses within the strict feature whitelist. **Only deterministic validation code** may promote a rule, change risk sizing, pause a cell, or stage a parameter set. Regardless of what Gemini says, `GateChain` enforces `LIVE` learned rules deterministically.

---

## 2. What Data Is Stored (`trade_features`)

Every taken trade (`LIVE`, `PAPER`, `BACKTEST`) and every blocked/skipped setup (`BLOCKED`) is stored in the versioned `trade_features` table (`schema_version = 1`), with strict separation between:
- **Pre-Entry Features (all knowable BEFORE dispatch):** `symbol`, `mode`, `direction`, `session`, `entry_hour_utc`, `weekday`, `htf_consensus`, `htf_per_tf_json`, `htf_bias_conflict`, `regime`, `m15_atr_14`, `atr_percentile`, `spread_pct_of_sl`, `sl_atr_mult`, `m15_swing_distance_r`, `planned_rr`, `adr_used_pct`, `dealing_range_pct`, `minutes_to_news`, `trigger_type`, `m1_candle_stats_json`, `correlation_open_count`, `consecutive_losses`, `entry_price`, `sl`, `tp1`, `tp2`.
- **Outcome Columns (strictly blocked from rule proposal via `assert_no_feature_leakage`):** `realized_r`, `realized_pnl_usd`, `exit_reason`, `would_have_r`, `would_have_exit_reason`, `counterfactual_resolved_at_utc`.

Every `TradeAutopsy` row links to its corresponding `TradeFeature` (`trade_feature_id`) so human-readable autopsies and the pattern miner operate on one dataset. `UNAVOIDABLE_VARIANCE` losses never generate rules.

---

## 3. How Rules & Parameters Are Validated

### A. Counterfactual Shadow Simulation (`counterfactual_simulator.py`)
Learning only from losses creates survivorship bias and over-filtering. For every `BLOCKED` setup, once its trade horizon elapses (`180m` SCALP / `1440m` SWING), the simulator replays real subsequent XM Global bars through the **exact same `simulate_position_manager_bar_step` + `xm_fee_engine.calculate_trade_friction`** exit engine used by `StrategyBacktester` and stores `would_have_r`. This lets the UI report for every rule:
> *"Rule X blocked N setups (M resolved): avoided A R, missed B R (net C R)."*

### B. Deterministic Pattern Miner (`pattern_miner.py`)
- Searches whitelisted single-feature and 2-feature conjunction hypotheses (pure NumPy/Pandas, seeded RNG recorded on `learning_runs`).
- Splits data **chronologically** into `Train (50%) | Embargo | Validation (25%) | Embargo | Test (25%)`.
- Requires:
  - Total resolved history `>= 100` (`min_history`) and subgroup support `>= 30` (`min_support`).
  - Subgroup expectancy `< 0` and positive train lift.
  - Bootstrap 95% CI on lift strictly `> 0` on **both** Validation and Test folds (no sign flip, CI does not include 0).
  - Permutation test p-value adjusted across ALL tested hypotheses via **Benjamini-Hochberg FDR** (`q <= 0.10`).

### C. Rule Lifecycle & Safety Rails (`lifecycle_manager.py`)
- **`CANDIDATE -> SHADOW`:** Only hypotheses passing the deterministic miner enter `SHADOW`.
- **`SHADOW -> LIVE`:** `SHADOW` rules are evaluated and logged on every setup WITHOUT blocking. They auto-promote to `LIVE` only after `>= 20` resolved counterfactual occurrences (`shadow_occurrences >= 20`) confirm a bootstrap 95% CI lower bound `> 0` on avoided-loss benefit (`-would_have_r`).
- **`LIVE -> DEPRECATED`:** Rolling exponential-decay re-scoring auto-demotes any `LIVE` rule whose benefit CI crosses `<= 0` (manual `LOCKED` rules are exempt).
- **Hard Safety Rails:**
  - Maximum `8` `LIVE` rules per pair (`AppSettings.max_live_rules_per_pair`).
  - **Over-filtering guard:** If `> 60%` of the last 100 setups on a pair are blocked (`AppSettings.max_block_rate_pct`), the system logs a `WARNING` `SystemHealthEvent` (`"over-filtering"`) and automatically reverts the newest `LIVE` rule on that pair back to `SHADOW`.
  - **Contradiction detector:** Flags any two `LIVE` rules on the same `(symbol, mode)` whose conditions contradict or cover the entire domain (`contradicts_rule_code`).

### D. Anchored Walk-Forward Parameter Optimizer (`param_optimizer.py`)
Optimizes ONLY whitelisted parameters (`sl_atr_mult`, `tp_atr_cap`, `m1_body_min_pct`, `m1_wick_min_pct`, `min_rr_scalp`, `min_rr_swing`, `plan_ttl_min`) with anchored expanding-window splits, a grid-neighbor stability check, and an OOS improvement requirement over baseline. Qualifying sets are stored in `param_sets` as `SHADOW` and require explicit operator approval (`POST /api/learning/param-sets/{id}/approve`).

---

## 4. How to Read the Edge Panel & Adaptive Risk

Open **Strategy Lab → Edge & Learning Engine**:
- **Expectancy ± 95% CI (`[ci_low, ci_high]`):**
  - If `ci_low <= 0` or sample count `n < 20`, the banner states: **"No Proven Edge Yet — PAPER Trading Recommended."**
  - With `live_edge_gate_enabled = True` (default ON), `LIVE AUTO` execution is automatically blocked until `ci_low > 0` (`n >= 20`) OR the operator records an explicit typed override (`POST /api/learning/edge-gate/override` with exact confirmation phrase `OVERRIDE EDGE GATE`). `DEMO`, `PAPER`, `COPILOT`, and `MONITOR` are unaffected.
- **Scorecards & Adaptive Risk Multiplier (`[0.25, 1.00]`):**
  - Measured per `(strategy_id, symbol, mode, session, regime, direction)`.
  - The multiplier can **ONLY reduce risk** (`0.25x` to `1.00x`) — it never exceeds the user's configured risk % or the `$50` per-trade risk cap.
  - Cells with `ci_high < 0` (`n >= 15`) are marked `PAUSED` (logged as blocked counterfactuals so they can earn their way back if market regime shifts).

---

## 5. How to Roll Back Any Change

Every automated decision is logged and immediately reversible:
1. **Demote / Disable a Rule:** In **Strategy Lab → Edge & Learning Engine → Rule Lifecycle Board**, click `Shadow` or `Deprecate` (or `POST /api/learning/rules/{id}/status` with `{"status": "DEPRECATED"}` or `"RETIRED"`).
2. **Lock a Known-Good Rule:** Click `Lock` (`{"status": "LOCKED"}`) to prevent automated demotion.
3. **Disable Adaptive Risk or Edge Gate:** Toggle `adaptive_risk_enabled` or `live_edge_gate_enabled` in Settings (`PUT /api/settings`) or submit a time-bounded typed override (`POST /api/learning/edge-gate/override`).
4. **Revert a Parameter Set:** Approve a previous version in `param_sets` or reset `sl_mode_scalp`/`sl_mode_swing` back to `M15_STRUCTURE`.
5. **Inspect Audit Trail & Export Data:** Use **"Why Was This Trade Taken / Blocked?"** (`GET /api/learning/explain/{id}`), `GET /api/trades/{id}/audit-trail`, `GET /api/learning/runs`, or download the full `trade_features` CSV (`GET /api/learning/features/export`).

---

## 6. Forward-Test Checklist (Before Ever Enabling `LIVE AUTO`)

1. **Mode:** Run strictly in `PAPER` or `DEMO` account (`active_account_type = DEMO`) first.
2. **Minimum Sample Size:** Accumulate at least **50–100 closed trades** (minimum 30 per active `(symbol, mode)` cell) across multiple sessions/weeks before judging edge.
3. **Key Metrics to Verify:**
   - Overall rolling expectancy **lower 95% CI bound (`ci_low`) > 0.00R**
   - Realized Profit Factor **>= 1.25** after XM spread, slippage, and swap
   - Max Drawdown strictly within configured daily (`<= 2.5%`) and weekly (`<= 5.0%`) limits
   - Rule block rate **<= 60%** per pair (zero active over-filtering or contradiction alerts)
   - Counterfactual net benefit positive for every `LIVE` learned rule
4. **Stop / Pause Rules:**
   - Immediately stop / revert to `MONITOR` or `HALTED` if daily DD hits limit (`2.5%`), consecutive losses hit kill-switch cap (`4`), rolling 30-trade expectancy `ci_high < 0`, or MT5 reconciliation shows unexpected slippage/rejections.
   - Start any future `LIVE` transition at minimum risk (`0.25%` / `0.01` lots) after passing the 60-second single-use `LIVE <CODE>` challenge and confirming `HALTED -> COPILOT` before `AUTO`.
