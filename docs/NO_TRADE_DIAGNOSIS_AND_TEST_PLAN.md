# Why no trade since 11 Dec 2026: diagnosis + full test plan

Read-only diagnosis run 14 Dec 2026, about 21:00 UTC (15 Dec, 02:30 IST), against the runtime DB `xm_trading_v2` and the running backend at 127.0.0.1:8000. No orders were placed, nothing was flattened, and no settings were changed.

## Current state (all healthy right now)

| Item | Value |
|---|---|
| Execution mode / account | `AUTO` / `DEMO`, paper trading off |
| MT5 bridge | connected, DEMO profile |
| MySQL, watchdog, startup validator | healthy, `auto_ready=true` |
| Circuit breaker / RiskGovernor | `HEALTHY`, pre-trade check `ALLOWED` (daily DD 0%, 0 consecutive losses) |
| Open positions | 0 / 5 |
| Last automated fill | **11 Dec 2026 11:45 UTC** (BTCUSD# scalp, ledger #54) |
| Since then | only 2 manual BTC trades (#55, #56; +$621, closed 14 Dec 20:22 UTC) |

## Timeline: what actually stopped the trading

| When (UTC) | What happened | Evidence |
|---|---|---|
| 11 Dec | Last 3 automated entries. 51 signals blocked the same day: mostly **GEOMETRY_RR** and **CORRELATION_CAPS** | `trade_features`, `gemini_analysis_reports` (CAP_REJECTED 19, GEOMETRY_REJECTED 19, HTF counter-trend 12) |
| 11 Dec 12:00 | **The scanner stopped writing reports** | no `gemini_analysis_reports` rows from 11 Dec 12:00 until 14 Dec 11:xx |
| 12 Dec 02:21 | **Auto-HALT: `MONTHLY_DD_KILL_SWITCH`** (peak-to-trough DD ≥ monthly limit). In the same second, the ledger/broker divergence monitor started **blocking new entries**, 3,546 times, until 12:37 | `system_health_events` KILL_SWITCH + DIVERGENCE_MONITOR |
| 12 Dec 07:04 | Reconciler bulk-closed about 8 stale ledger rows in the same second | `trade_ledger.closed_at_utc` identical |
| 12–13 Dec | Weekend: forex closed, but **crypto (BTC/ETH/SOL/XRP) was not scanned either**, because the system was HALTED | zero reports |
| 14 Dec 12:02–12:03 | Scanner back on AUTO. Gemini gave **11 EXECUTE signals** (BTC, EUR, GBP, GBPJPY, USDCAD, SOL; confidence 0.82–0.88). **All 11 were blocked by `CIRCUIT_BREAKER_ACTIVE`** | reports with `execution_status=CIRCUIT_BREAKER_ACTIVE` |
| 14 Dec 12:03–21:00 | About 150 more scans, every one **WAIT** (82 bearish-watch, 108 no bias). No `PRE_TRIGGER` and no armed trade plan | reports, `trade_plans` (last armed **10 Dec 23:45**) |

## Blockers ranked by impact

1. **Monthly DD kill switch auto-HALTED the system on 12 Dec 02:21 UTC.** About 2.5 days with zero scanning, crypto included. It fired in the same second as the divergence alarm, which points to a **bad equity snapshot during an MT5 glitch**: equity momentarily read low or zero, which looks like a huge drawdown. A real 10%+ loss is unlikely here; equity is now $1,622 with only small losses on 10–12 Dec. **Fix:** in `risk_governor.evaluate_kill_switches`, skip the drawdown kill switches when `snap.is_stale`, when the snapshot source is not live MT5, or when equity is 0; require 2 consecutive breaches; and log equity, peak and source in `details_json`.
2. **The in-memory circuit breaker blocked all 11 good signals on 14 Dec.** The breaker in `scheduler._check_daily_drawdown_circuit_breaker` latches until **next UTC midnight + 5 min** and lives only in memory, so its reason is lost (no DB/health event row). It was cleared later, but by then Gemini had gone to WAIT. **Fix:** persist every trip and clear to `system_health_events`; show the reason in the UI. "CB HEALTHY" in the header hid it afterwards.
3. **Stage A no longer produces `PRE_TRIGGER` plans (none since 10 Dec).** The M1 trigger watcher (Stage B) has had nothing to watch for 4 days, so the only path to an entry is a direct Gemini `EXECUTE_*`. Check the Gemini supervisor prompt/output parsing changes made around 10–11 Dec (`gemini_supervisor.py`, `market_packet.py` are modified in the working tree).
4. **GEOMETRY_RR is the #1 gate rejection** (67 of 127 blocks since 8 Dec), then CORRELATION_CAPS (28) and HTF counter-trend (12). Plans keep getting invalidated with "nearest M15 TP1 gives 0.12–0.35R < min_rr 1.30R". Gemini picks entries too close to the next M15 swing. Either feed the M15 target ladder into the prompt so Gemini only proposes where TP1 ≥ 1.3R, or let the arbiter try TP2 / the next swing before rejecting.
5. **The factory is disconnected from live.** `PromotionManager.dispatch_combination_signal` is never called, so no AI-researched strategy can trade (see `PAGE_MAP_AND_MERGE_PLAN.md`).
6. **Learned rules are NOT the cause.** They have blocked **0** live signals ever. But the over-filtering monitor (`lifecycle_manager.py` ~L310) is wrong: it mixes BACKTEST `TAKEN` rows with live `BLOCKED` rows from *any* gate, so it reports 100% "over-filtering" on pairs with no rules (ETH, SOL, XRP, SILVER, AUD), and it **demotes the newest LIVE rule** on a pair because of circuit-breaker or geometry blocks. Count only live rows where `blocked_by_rule_code IS NOT NULL`.
7. **EA heartbeat never recorded.** `trading_pair_bots.ea_last_heartbeat_utc` is NULL for all 14 pairs. Either PairChartBot.mq5 isn't attached or isn't writing heartbeats, so the PROTECT_ONLY backstop (naked-SL guard, DD breaker) may not be running.
8. **AI research LLM is failing**: 36× `LLM_API_ERROR` (1-hour backoffs) and 32× `LLM_INVALID_JSON` in 3 days. Live Gemini works, so check which key/model the research lab uses.

## Section-by-section verification checklist

Run each against **DEMO** with the backend up. ✓ = verified in this pass.

**A. Platform and connectivity**
- [✓] `/api/health` healthy; MySQL, MT5 bridge, watchdog up
- [ ] MT5 terminal: algo trading enabled, account logged in, symbols with `#` suffix visible in Market Watch
- [ ] PairChartBot.mq5 attached to each chart in `PROTECT_ONLY`; `python_heartbeat.json` refreshing; `ea_last_heartbeat_utc` populated
- [ ] Scheduler loop alive: new `gemini_analysis_reports` row per enabled pair every ~120 s

**B. Mode and risk state**
- [✓] `execution_mode=AUTO`, `active_account_type=DEMO`
- [✓] RiskGovernor pre-trade `ALLOWED`; `risk_governor_state` has no pause/halt/lock
- [ ] Kill switches: simulate a stale/zero equity snapshot → must NOT halt (after fix #1)
- [ ] Circuit breaker trip writes a health event and its reason is visible in the UI (after fix #2)

**C. Stage A: HTF bias → M15 → Gemini TradePlan**
- [ ] HTF consensus (H4/H2/H1) non-NEUTRAL on at least some pairs; neutral skips counted
- [ ] Gemini returns schema-valid JSON; `PRE_TRIGGER` produces an `ARMED` row in `trade_plans`
- [ ] Cache / neutral-skip not suppressing every call

**D. Stage B: M1 trigger watcher**
- [ ] Armed plan → M1 sweep/displacement trigger fires → candidate sent to gate chain
- [ ] TTL expiry and invalidation reasons recorded

**E. Gate chain (each gate tested pass + fail)**
- [ ] Session matrix · news blackout · spread · geometry/RR (BUY `sl<entry<tp1<=tp2`, SELL inverse) · risk engine · learned rules · HTF counter-trend · Friday gap · 1-position lock · circuit breaker · cooldown · correlation/currency caps · open-risk R/USD caps
- [ ] Each rejection writes `blocked_by_gate` to `trade_features`

**F. Execution**
- [ ] `risk_engine.calculate_lot_size` uses live symbol specs; lots ≥ `volume_min`, step-aligned
- [ ] `order_executor` sends with SL/TP1/TP2, magic 1001 (scalp) / 2001 (swing), unique `idempotency_key`
- [ ] Ledger row + audit trail written; Telegram execution alert sent
- [ ] COPILOT: staged → `/approve` → order; `/reject` → cancelled

**G. Position management**
- [ ] 4-tier HWM, 70% partial at TP1, BE shift, M15 runner trail on a DEMO trade
- [ ] Deal reconciler: closed-at-broker ⇒ ledger CLOSED once (no bulk stale rows); divergence monitor clears itself

**H. Learning and rules**
- [✓] 10 LIVE + 2 SHADOW learned rules; 0 live blocks so far
- [ ] Rule evaluated identically in live gates and `PIPELINE_REPLAY`
- [ ] Over-filtering monitor counts only rule blocks (after fix #6)
- [ ] Nightly learning job runs; counterfactuals resolved

**I. Strategy factory / AI research**
- [ ] LLM proposal → DSL validator → backtest/WF/holdout → lifecycle row
- [ ] Data pre-check: no LLM spend on pairs/TFs lacking history
- [ ] `dispatch_combination_signal` wired into the live scan (SHADOW logs only)

---

## Prompt for Antigravity (copy everything below)

```
You are auditing and testing "TP Portal / AIBrain", an automated multi-asset trading system for
XM Global MetaTrader 5, on Windows at E:\AIBrain. Read AGENTS.md, RUNBOOK.md, docs/INVARIANTS.md,
docs/PAGE_MAP_AND_MERGE_PLAN.md and docs/NO_TRADE_DIAGNOSIS_AND_TEST_PLAN.md first.

Stack: FastAPI backend (backend/app, runs at 127.0.0.1:8000), React/Vite frontend (frontend/, port 3033),
XAMPP MySQL (runtime DB xm_trading_v2, test DB xm_trading_v2_test), MT5 via the Python MetaTrader5
package plus mt5_ea/PairChartBot.mq5. Tests: `.venv\Scripts\python -m pytest -q` (baseline 352 passed;
tests must use xm_trading_v2_test only).

HARD SAFETY RULES
- DEMO account only. Never switch to LIVE, never call /api/accounts/live-challenge.
- Never flatten, close or modify positions you did not open in this test run. Never call any FLATTEN endpoint.
- Never print, log or commit secrets or .env values. Auth: Authorization: Bearer <API_AUTH_TOKEN> read from .env in code, never echoed.
- Do not drop tables or delete user data. Do not revert uncommitted working-tree changes (the DSL
  validator fix and backend/app/strategy_factory/ are intentionally uncommitted).
- Gemini only produces JSON TradePlans; it must never manage ticks, BE, partials or trailing.

PROBLEM
No automated trade has executed since 11 Dec 2026 11:45 UTC. A read-only diagnosis found:
1) 12 Dec 02:21 UTC MONTHLY_DD_KILL_SWITCH auto-HALT at the same second as a ledger/broker divergence
   alarm, suspected false trip from a stale/zero equity snapshot (core/risk_governor.py evaluate_kill_switches).
2) 14 Dec 12:02 UTC: 11 Gemini EXECUTE signals all blocked by the in-memory circuit breaker
   (ai_brain/scheduler.py _check_daily_drawdown_circuit_breaker), whose reason is never persisted.
3) No PRE_TRIGGER plans since 10 Dec; the M1 trigger watcher (ai_brain/m1_trigger_watcher.py) has had nothing to watch.
4) GEOMETRY_RR is the top gate rejection (nearest M15 TP1 < 1.3R).
5) PromotionManager.dispatch_combination_signal (strategy_factory/promotion_manager.py) has no production caller.
6) Over-filtering monitor (ai_brain/learning/lifecycle_manager.py ~L310) counts all gate blocks + backtest rows and wrongly demotes LIVE rules.
7) trading_pair_bots.ea_last_heartbeat_utc is NULL for every pair.

YOUR TASKS
A. Independently verify or refute each of findings 1–7 with evidence (SQL against xm_trading_v2 read-only,
   code references file:line, API responses). Report anything you find that contradicts them.
B. Walk the full flow and test every section in the checklist in docs/NO_TRADE_DIAGNOSIS_AND_TEST_PLAN.md
   (A Platform … I Strategy factory). For each item: PASS / FAIL / NOT TESTABLE, with evidence.
C. For every gate in backend/app/ai_brain/gate_chain.py, write or confirm a pytest that proves it passes a
   valid candidate and rejects an invalid one with the right code, and that the rejection is written to
   trade_features.blocked_by_gate. Run the whole suite against xm_trading_v2_test.
D. End-to-end DEMO dry run: with execution_mode AUTO on the DEMO account, force one pair through
   Stage A → Stage B → gate chain → order_executor using a minimum-lot order with valid SL/TP1/TP2, confirm
   ledger row, audit trail, magic number, idempotency key, Telegram alert, and PositionManager handling,
   then let it close by its own SL/TP. If any step would need LIVE or touching existing positions, stop and report.
E. Propose (do not merge without the owner's approval) minimal fixes for 1, 2, 3, 6 and 7, each with a test.

OUTPUT
A single markdown report: findings table (confirmed / refuted / new), checklist results, test results
(counts before/after), and a prioritised fix list with file:line references.
```
