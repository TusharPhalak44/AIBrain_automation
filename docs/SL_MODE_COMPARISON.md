# AIBrain V4 Phase 4.1 — Stop-Loss Mode Backtest Comparison (`M15_STRUCTURE` vs `M5_ATR` vs `M1_SWEEP`)

- **Generated (UTC):** `2026-12-08 16:03:27 UTC`
- **Window:** `2026-09-08T00:00:00Z` to `2026-12-08T00:00:00Z` (`H1` primary + closed `M15`/`H1`/`H2`/`H4`/`D1` real XM Global MT5 bars)
- **Mode:** `PIPELINE_REPLAY` (`AI_RULES_ONLY`, deterministic exits, XM friction model)
- **Default Unchanged:** `sl_mode_scalp = M15_STRUCTURE`, `sl_mode_swing = M15_STRUCTURE`

> **Honesty Note:** Historical backtest comparisons measure trade frequency, R-multiples, and gate sensitivity on past XM Global bars; they do not guarantee future results.

| Symbol | Style | SL Mode | Trades | Win Rate % | Net R | Avg R | Profit Factor | Max DD % |
|--------|-------|---------|--------|------------|-------|-------|---------------|----------|
| `GOLD#` | `SCALP` | `M15_STRUCTURE` | 1 | 100.00% | +0.45R | +0.450R | 99.00 | 0.00% |
| `GOLD#` | `SCALP` | `M5_ATR` | 1 | 100.00% | +0.45R | +0.450R | 99.00 | 0.00% |
| `GOLD#` | `SCALP` | `M1_SWEEP` | 0 | 0.00% | +0.00R | +0.000R | 0.00 | 0.00% |
| `EURUSD#` | `SCALP` | `M15_STRUCTURE` | 0 | 0.00% | +0.00R | +0.000R | 0.00 | 0.00% |
| `EURUSD#` | `SCALP` | `M5_ATR` | 0 | 0.00% | +0.00R | +0.000R | 0.00 | 0.00% |
| `EURUSD#` | `SCALP` | `M1_SWEEP` | 0 | 0.00% | +0.00R | +0.000R | 0.00 | 0.00% |
| `BTCUSD#` | `SWING` | `M15_STRUCTURE` | 0 | 0.00% | +0.00R | +0.000R | 0.00 | 0.00% |
| `BTCUSD#` | `SWING` | `M5_ATR` | 0 | 0.00% | +0.00R | +0.000R | 0.00 | 0.00% |
| `BTCUSD#` | `SWING` | `M1_SWEEP` | 0 | 0.00% | +0.00R | +0.000R | 0.00 | 0.00% |

## Interpretation
- **`M15_STRUCTURE` (current default):** Enforces a `1.2x M15 ATR` stop-loss floor. Combined with M15-anchored structural TP1 targets, many aligned setups fail the `M15_NO_VALID_TARGET` R:R floor because the SL is wider than the nearest M15 swing.
- **`M5_ATR`:** Uses a `1.0x M5 ATR` (min `0.45x M15 ATR`) structural SL, letting closer M15 targets meet minimum net R:R while keeping volatility-scaled noise room.
- **`M1_SWEEP`:** Places SL strictly beyond the recent M1 sweep/invalidation wick (`min 0.35x M15 ATR + spread`), maximizing entry precision at the cost of higher sensitivity to M1 noise.

Operators can switch `sl_mode_scalp` or `sl_mode_swing` via Settings (`PUT /api/settings`) after forward-testing in `PAPER`/`DEMO`.
