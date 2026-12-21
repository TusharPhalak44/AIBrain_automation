# Profitability fix, 21 Dec 2026

## Short version

- The losing streak came from real faults: trades taken against or without a trend, swing stops inside normal noise, repeat entries at a level that had just failed, and scalps starved by the scan order. These are fixed.
- **The replay does not show that the system is now profitable.** Over 200 days and 7 pairs, both the old and the new rules lose slightly after costs, and the difference between them is within noise. On the last 92 days the new SWING rules did *worse* than the old ones.
- BTCUSD# SCALP made money in every replay window. So did GOLD# SWING, but on only 13 trades in 200 days. Neither is statistically proven. ETHUSD# and EURUSD# lost in every window tested, in both modes.
- With the owner's approval, trading resumed in `AUTO` on the demo account on 21 Dec at 10:08 IST. See "Resuming".

## The trades from the report

"New rules" re-runs the new trend filter and re-entry guard on the bars that existed at each entry.

| # | Trade | Net $ | What went wrong | New rules |
|---|---|---|---|---|
| 57-60 | BTCUSD# SWING SELL x4 | +12.77, +1.69, +22.67, +18.57 | Winners in an H1 range; stops on 57-59 were only 0.6-0.8x H1 ATR | **Would also be blocked** (no clean H4/H1 trend) |
| 61 | BTCUSD# SCALP SELL | -4.51 | Cut early by the adverse-structure exit | Allowed |
| 62 | ETHUSD# SWING SELL | -12.97 | Armed from a Gemini **WAIT at 25% confidence**, against the H1 trend | Blocked (trend) |
| 64 | GBPJPY# SWING SELL | +5.56 | Winner, no trend | Blocked (trend) |
| 65 | GBPJPY# SWING SELL | -12.56 | Same direction again about 100 minutes later, in chop | Blocked (trend) |
| 66 | BTCUSD# SWING SELL | -11.48 | Target invented: no real swing level on that side | Allowed, with a 1.75x wider stop |
| 67 | ETHUSD# SWING BUY | -12.21 | H1 range; spread was about 17% of the stop | Blocked (trend) |
| 68 | ETHUSD# SWING BUY | -13.00 | Same idea at the same level after #67 lost | Blocked (trend, re-entry guard) |

The filter removes four of the six losers, and also all five winners. On these trades it would have avoided about $51 of losses and given up about $61 of profit.

## Why there were no scalps

With both modes on, every scan was labelled SWING unless a sandbox strategy happened to fire, so Gemini was asked about swings and got swing targets. Since 14 Dec there were 1,762 swing WAITs against 225 scalp ones, and one scalp trade.

On the last 14 days of bars the split is now 537 scalp / 562 swing. Each scan works out session, cooldown, trend filter and targets for both modes. If only one mode is tradeable it gets the scan; if both are, they take turns every 15 minutes. The mode chosen by the scan is used all the way through; a label in the model's answer can no longer switch it.

## Overridden and duplicated rules removed

| Was | Now |
|---|---|
| The arbiter read `has_valid_target` / `sl_candidate`; the engine writes `valid_target` / `candidate_sl`. "Structure beats model prices" never ran live, and was skipped for single candidates | Same keys. Every candidate is checked against targets for its own mode, direction and entry |
| SWING stops and targets came from M15 swings, floor 1.0x H1 ATR | H1 swing + buffer, floor 1.5x, cap 3x H1 ATR; H1/H4 target levels |
| A stop that was too tight went through as given | Widened to the structural stop; lots are sized from it, so the $ risk is unchanged. The R:R gate then decides |
| NEUTRAL trend: scalp blocked, swing allowed at half risk (gate, watcher and skip policy each had a copy) | NEUTRAL blocks both, in one function (`consensus_for_mode`) |
| Three definitions of "ADR used" (scan gate, prompt, post-check) | One: today's range / ADR14 from the target engine |
| Prompt had its own chop rule (ADX < 18), an "R:R >= 1.5" exception and "M15 targets only" | Prompt is given the numbers the code enforces |
| Gemini was told to obey rules the gate cannot evaluate | Only enforceable rules are listed |
| A WAIT at any confidence could arm a trade | Needs 50% confidence and the trend direction |
| "Keeping existing plan" still armed a second plan | It keeps the existing one |
| Lessons block crashed on an undefined name and was silently dropped | Works |
| Backtests raised live rule trigger counts, saw more history than live, and rejected every GBPJPY# trade because yen notional was read as dollars | All three fixed; cooldown and re-entry guard added to the replay |
| Risk screen: the 8-second refresh undid unsaved pair toggles and spread caps, and Save wrote all 14 pairs, so a failed load could switch every pair on | Edits are kept until saved, and only edited pairs are sent |

R:R minimums were already in one place (`risk_engine.py`: blended 1.20 scalp, 1.50 swing); only a stale comment still said 1.65.

Also added: the re-entry guard (`reentry_guard.py`). After a loss, the same pair and direction needs a fresh H1 break of structure (24 h at most), and two losses end the day for a pair.

Left alone on purpose: the exit ladder (alternatives tested the same), risk %, lot caps and drawdown limits.

Checked and found correct: the settings form saves and loads the same fields; per-trade risk is the lower of the pair and account setting; the one-position lock treats `BTCUSD` and `BTCUSD#` as the same pair (the old failing test was wrong, not the lock).

## Data cleared

Backup first: `backups/pre_reset_2026-12-21_0837.sql` (full database). Old values of every changed row: `backups/cleared_2026-12-21.json`. Both stay on this machine and out of git. No trades were deleted.

- 6 armed plans expired: 190, 193, 194, 195, 207, 208.
- 14 learned rules set to DEPRECATED: 1-7, 9-15. None had shadow evidence; rule 10 had a *negative* measured effect and had fired 106 times.
- 14 AI lessons built from those rules expired.
- Report baseline restarted ("Epoch 3", $1,613.76). Older trades are still under the previous epoch.
- Close times corrected from broker history for #57-60 (all four had been stamped 23:12:50, the time the database came back) and by seconds for #67-68. The cause is fixed too.

## Replay results

Method: 15-minute entries, exits stepped on 5-minute bars, spread and swap included, one position at a time, no Gemini. R is per position. "Old" is commit `6f42bcf` with only the GBPJPY# margin bug fixed.

Last 92 days (20 Sep - 21 Dec), old then new:

| Pair | Mode | Trades | Win | PF | Exp. R | Total R | Max DD R | Trades | Win | PF | Exp. R | Total R | Max DD R |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BTCUSD# | SCALP | 114 | 71.9% | 1.49 | +0.152 | +17.32 | 5.49 | 82 | 74.4% | 1.54 | +0.155 | +12.68 | 5.59 |
| BTCUSD# | SWING | 67 | 70.1% | 1.46 | +0.151 | +10.1 | 6.23 | 53 | 58.5% | 1.14 | +0.058 | +3.1 | 6.94 |
| ETHUSD# | SCALP | 101 | 59.4% | 0.55 | -0.209 | -21.07 | 22.88 | 60 | 53.3% | 0.48 | -0.272 | -16.33 | 18.13 |
| ETHUSD# | SWING | 57 | 66.7% | 0.76 | -0.091 | -5.18 | 6.78 | 47 | 59.6% | 0.78 | -0.089 | -4.16 | 8.56 |
| GBPJPY# | SCALP | 16 | 75.0% | 1.98 | +0.278 | +4.44 | 2.49 | 13 | 84.6% | 3.66 | +0.473 | +6.15 | 1.37 |
| GBPJPY# | SWING | 17 | 64.7% | 1.11 | +0.043 | +0.73 | 2.72 | 23 | 60.9% | 0.64 | -0.134 | -3.07 | 4.61 |
| GOLD# | SCALP | 44 | 61.4% | 0.94 | -0.025 | -1.08 | 5.02 | 33 | 60.6% | 0.83 | -0.07 | -2.31 | 6.03 |
| GOLD# | SWING | 29 | 65.5% | 1.17 | +0.06 | +1.75 | 2.95 | 5 | 40.0% | 1.3 | +0.184 | +0.92 | 2.04 |

200 days, 7 pairs (those four plus EURUSD#, USDJPY#, SILVER#):

| Mode | Rules | Trades | Win | PF | Exp. R (95% range) | Total R | Max DD R |
|---|---|---|---|---|---|---|---|
| SCALP | old | 595 | 63.5% | 0.84 | -0.065 (+/-0.074) | -38.8 | 57.2 |
| SCALP | new | 411 | 63.5% | 0.84 | -0.064 (+/-0.088) | -26.1 | 47.0 |
| SWING | old | 317 | 59.9% | 0.78 | -0.094 (+/-0.102) | -29.9 | 41.4 |
| SWING | new | 372 | 57.5% | 0.80 | -0.078 (+/-0.090) | -29.2 | 35.7 |

Reading it: scalps lose less mainly because there are fewer of them; the result per trade is unchanged. Swings are a wash. The chop filter is SWING-only because on scalps it removed trades without improving them.

## Resuming (approved by the owner, 21 Dec)

- The losing-streak stop used to count the last closed trades whatever happened since, so leaving `HALTED` halted again at once. It now counts only losses closed after the operator leaves `HALTED` (`risk_governor_state.loss_streak_reset_at_utc`). The limit (4), the 4-hour pause and all drawdown locks are unchanged, and a pause already earned still runs out. The daily four-stop-loss breaker uses the same count.
- Switching between modes without a halt does not reset the count.
- ETHUSD# and EURUSD# turned off. Old values, both pairs: `enabled=1, scalp_enabled=1, swing_enabled=1`. New: all 0.
- Backend restarted on commit `13045d5` with no open trades; the broker reports the account as demo.
- First 24 minutes in `AUTO` (10:08-10:32 IST): no errors, no re-halt, no new plans or trades. Both modes were scanned; the mode was recomputed from live bars because the log does not name it. One full AI decision, an AUDUSD# SWING WAIT for lack of trend.

## First trade and follow-up fixes (21 Dec, evening)

Trade #125, BTCUSD# SCALP SELL, 0.02 lots, entry 45866.65. Broker deals: 0.01 closed at 45499.85 (+$3.67), 0.01 at 45557.05 (+$3.10). Total +$6.77, about 1.39R.

- **The bot froze while this trade was winning.** Between 13:44 and 14:22 IST a new equity peak left the risk-state row locked while a scan waited for Gemini, and each following check blocked everything for up to 50 s. The chart EA lost the Python heartbeat, went to its emergency mode, took the half close and trailed the stop to 45555.88. So the EA, not `position_manager.py`, managed this exit. Fixed: baselines are saved in their own short transaction that never waits.
- The ledger now follows the broker's stop, including stops moved by the EA.
- Current-epoch lists leave out cancelled rows opened before the baseline.
- BRENTCash# is not scanned by hand and has no radar card.
- The AI setup prompt was cut at 3500 characters and lost its parameter list. It is now sent whole (limit 5000).

**Correction: a test of mine ran on the live database.** `test_loss_streak_resume.py` ran there four times on 21 Dec, about 09:57-10:07 IST, in `HALTED` with no open trades. It:

- added and removed 56 fake trades, which is why ledger ids jump from 68 to 125;
- deleted the DEMO risk-state row, so the peak equity restarted at 1613.76 instead of 1678.34. Restored to 1678.34 the same evening (it read 1620.53);
- left eight false KILL_SWITCH rows in `system_health_events`, ids 4425-4432 (not removed).

Earlier ledger rows and settings match the backup taken before the work. Pytest now refuses any database other than `xm_trading_v2_test*`.

**Guidance rules switched off** (`operator_rules.active` 1 -> 0): 9, 10, 14, 15. Their only backtest (runs 11, 10, 6, 5, all marked LEGACY_SESSION_BUG) had 0 trades. Old rows are in `backups/repair_2026-12-21.json`. To undo: `UPDATE operator_rules SET active=1 WHERE id IN (9,10,14,15);`. "Activate all confirmed" in the UI also turns them back on, and "Delete inactive" deletes them.

Still active although the text says "0t": 11 and 12 (a handful of trades), 13 (93 out-of-sample trades, -0.42R), 16 (27, -0.40R), 17 (243, -0.29R). Rule 18 shows run 3's numbers, which belong to session_breakout_v1, but it is scoped to liquidity_sweep_fvg_v1 (run 2: 222 trades, -0.47R). Both setups lost, so the rules point the right way with the wrong text. These rules steer AI research only, not live trades.

## Remaining risks

1. **No proven edge.** Gemini's choice of trades is not in the replay, so only live demo results can show whether it adds anything.
2. Pair choice matters more than these rules. Results by pair are above.

## Tests

- Before: 419 passed, 1 expected failure. After: 454 passed, 0 failed (full suite in four parallel parts, each with its own test database via `TEST_DB_SUFFIX`). The new tests include a full scan that arms a plan in each mode.
- One older test (`test_v4_phase1_ssot.py`, plan dispatch) fails if it runs straight after `test_short_swing_and_pnl_reset.py`, because that file leaves an open GOLD# row in the test database. It passes in the normal order.
- Front end: type check and `npm --prefix frontend run build` succeed. The risk screen fix was not click-tested in a browser.
- On the last 14 days of bars for 7 pairs, scans with a tradeable setup split 537 SCALP / 562 SWING.
