# AIBrain V4 Phase 4.2 — Per-Gate Rejection Counts Report

- **Generated (UTC):** `2026-12-08 16:03:27 UTC`
- **Window:** `2026-09-08T00:00:00Z` to `2026-12-08T00:00:00Z` (`PIPELINE_REPLAY`, `AI_RULES_ONLY`)

Shows exactly how many setups each deterministic gate rejects under the current `M15_STRUCTURE` SL floor versus tighter `M5_ATR` and `M1_SWEEP` modes, exposing over-restrictive floors with empirical data.

| Symbol | SL Mode | Accepted Trades | `GEOMETRY_RR` | `HTF_CONSENSUS` | `M15_NO_VALID_TARGET` | `SESSION_MATRIX` | `TRIGGER_CANDLE` |
|--------|---------|-----------------|---|---|---|---|---|
| `GOLD#` | `M15_STRUCTURE` | 1 | 2 | 785 | 662 | 4 | 13 |
| `GOLD#` | `M5_ATR` | 1 | 2 | 785 | 632 | 4 | 43 |
| `GOLD#` | `M1_SWEEP` | 0 | 31 | 785 | 463 | 33 | 158 |
| `EURUSD#` | `M15_STRUCTURE` | 0 | 1 | 673 | 846 | 3 | 17 |
| `EURUSD#` | `M5_ATR` | 0 | 1 | 673 | 826 | 3 | 37 |
| `EURUSD#` | `M1_SWEEP` | 0 | 5 | 673 | 775 | 15 | 72 |
| `BTCUSD#` | `M15_STRUCTURE` | 0 | 2 | 1140 | 1011 | 0 | 11 |
| `BTCUSD#` | `M5_ATR` | 0 | 3 | 1140 | 987 | 0 | 34 |
| `BTCUSD#` | `M1_SWEEP` | 0 | 41 | 1140 | 877 | 3 | 103 |

## Key Observation
- Under `M15_STRUCTURE`, `M15_NO_VALID_TARGET` is the dominant bottleneck because a `1.2x M15 ATR` stop floor requires a distant opposing M15 swing to clear `min_rr` (`1.15R` SCALP / `1.30R` SWING).
- Comparing rejection counts side-by-side against `M5_ATR` and `M1_SWEEP` reveals how much setup flow is unlocked when stop placement matches lower-timeframe precision.
