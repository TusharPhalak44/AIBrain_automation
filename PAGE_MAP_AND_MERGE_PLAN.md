# TP Portal — Page Map, Duplicates & Merge Plan (2026-12-15)

Status: **IMPLEMENTED (2026-12-15) — §5 backend fixes + §4 6-workspace merge applied and verified.**

## 1. Current page map (frontend → API → backend table/engine)

| Sidebar workspace | Tab / sub-tab | API used | Backend source of truth |
|---|---|---|---|
| Terminal Cockpit | chart, order ticket, position controls | `candles`, `trades.executeManualOrder`, `ai.position*` | MT5 actor, order_executor, position_manager |
| **AI Brain & Rules** | A. Live Radar & Scanner | `ai.scan*`, `ai.getUpcomingSetups`, `ai.getReports`, `ai.getNews` | scheduler → arbiter → gate_chain |
| | B. Rules Vault | `ai.getRules`, `ai.updateRuleStatus` | `learned_pair_rules` (enforced by rule_engine in live gates) |
| | C. **Strategy Lab & Prompt Studio** | embeds the **entire `StrategyLabTab`** + prompt preview | — (copy of the Strategy Lab workspace) |
| | D. System Hygiene & Telegram | `ai.cache*`, `telegram.*` | cache_manager, telegram_notifier |
| Trade Book & Forensics | ledger, audit trail, run forensics | `trades.*`, `ai.runForensics`, `reports` | `trade_ledger`, forensic_learner |
| **Strategy Lab & AI** | Python Sandbox / Backtester + AI Strategy Lab auto-research | `strategies.*`, `aiBrain.savedStrategies*`, `aiResearch.*`, `factory.promote`, `data.backfill` | sandbox, backtester, strategy_factory |
| | Strategy Leaderboard | `factory.*` | `combinations` + `combination_lifecycle` |
| | AI Forensics & Learned Rules | `ai.getAutopsies`, `ai.getRules`, `ai.updateRuleStatus` | `trade_autopsies`, **`learned_pair_rules` (same as Rules Vault)** |
| | Edge & Learning Engine | `learning.*` (incl. `learning.getRules`, `learning.updateRuleStatus`) | **`learned_pair_rules` again**, `trade_features`, scorecards |
| Risk & Pair Settings | pairs matrix, guardrails, hardening panel | `ai.getScannerConfig`, `ai.getRiskGuardrails`, `system.*` | risk_engine, risk_governor |
| Settings modal | MT5, DB, Gemini, Telegram token | `accounts.*`, `dbAdmin.*`, `settings.*`, `telegram.*` | `app_settings`, `mt5_account_profiles` |

## 2. Duplicates found

### UI duplicates
1. **Strategy Lab is rendered twice.** `AIBrainTab` sub-tab C mounts `<StrategyLabTab/>` (AIBrainTab.tsx:1267) — the same component as the "Strategy Lab & AI" workspace. Everything in the screenshot under "Strategy Lab & Prompt Studio" is a second copy.
2. **One rules table, three screens.** `learned_pair_rules` is listed and edited in: Rules Vault (AI Brain B), AI Forensics & Learned Rules (Strategy Lab), and the Edge & Learning Engine rule board.
3. **Telegram configured in two places.** AI Brain → Hygiene "Telegram Notification Center" and Settings modal → Telegram (both call `detectChatId`).
4. **Two "saved strategy" vaults.** `strategies/saved-vault` (bookmarked `backtest_runs`) and `ai-brain/saved-strategies` (`saved_strategies`), both shown in Strategy Lab.

### Backend logic duplicates
5. **Two rule-status endpoints for the same table**: `POST /api/ai-brain/rules/{id}/status` and `POST /api/learning/rules/{id}/status`. They had drifted: the ai-brain one rejected `SHADOW` (fixed in this pass).
6. **Two "rules" concepts with confusing labels**: `learned_pair_rules` (live gate filters, 10 LIVE + 2 SHADOW) vs `operator_rules` (DON'T guidance fed to the LLM generator only, 18 rows, **0 active**). The "Active rules 0" card counts `operator_rules`, so it looks like it contradicts "12 LIVE".
7. **Two strategy engines**: Python Sandbox (`strategy_scripts`, pair-assigned, feeds the live arbiter as `SANDBOX_STRATEGY`) and the AI Strategy Lab factory (`combinations`, DSL setups). They do not share a promotion path (see §3).

## 3. End-to-end flow check (runtime DB `xm_trading_v2`, read-only)

| Stage | Result | Evidence |
|---|---|---|
| Data | ⚠ partial | 58 proposals blocked `INSUFFICIENT_HISTORY` / `BLOCKED_NO_DATA` — the LLM is being paid to propose on pairs/TFs with no history |
| LLM setup proposal | ⚠ 30% failure | 72 of 237 proposals are `LLM_ERROR` |
| DSL validator | ✓ | normalization fix in working tree; tests cover it |
| Backtest / WF / holdout factory | ✗ nothing passes | latest lifecycle: 58 `INSUFFICIENT_DATA`, 24 `REJECTED`, 1 `RETIRED`, **0 `BACKTEST_PASSED`** |
| Review queue | ✗ bug | UI showed "Review (10)" vs 63 pending — queue was cut by the notebook's 50-row fetch (**fixed in this pass**) |
| Promotion → SHADOW → DEMO → LIVE | ✗ **disconnected** | `PromotionManager.dispatch_combination_signal` has **no caller in production code** (tests only). `combination_shadow_signals` = 0. Even a promoted combination would never emit a shadow signal, so SHADOW→DEMO (needs ≥30 signals) can never be met. |
| Learned rules in live gates | ✓ | rule_engine reads `learned_pair_rules` LIVE in gate_chain and PIPELINE_REPLAY |
| Live radar → arbiter → gate chain → MT5 | ✓ | scheduler: Gemini plan + `SANDBOX_STRATEGY` → `strategy_arbiter.arbitrate` → `gate_chain.evaluate` → `order_executor` |

## 4. Proposed merge (needs approval)

Target: 5 workspaces, each function in exactly one place.

| Workspace | Contents |
|---|---|
| Terminal Cockpit | unchanged |
| **Live Radar & Execution** (was AI Brain & Rules) | Radar & Scanner, Prompt Inspector button moved here. **Remove sub-tab C** (duplicate Strategy Lab). Move Cache Hygiene to Risk & Settings; drop the duplicate Telegram card (Settings modal keeps it). |
| Trade Book & Forensics | ledger + **Trade Autopsies** (moved from Strategy Lab's forensics tab) |
| **Strategy Lab** | Sandbox/Backtester · AI Auto-Research · Leaderboard & Promotion · one merged **Saved Strategies** list |
| **Rules & Learning** (new single home) | One rules board over `learned_pair_rules` (lifecycle + shadow stats + contradictions, from Learning Engine) replacing Rules Vault and the forensics rules list; Edge/scorecards; Operator DON'T-rules relabelled "LLM guidance rules" |
| Risk & Pair Settings | + cache hygiene |

Backend: keep `/api/learning/rules/{id}/status` as the one write path; make `/api/ai-brain/rules/{id}/status` a thin alias that calls it (kept so nothing breaks). No tables dropped.

## 5. Recommended improvements (priority order)

1. **Wire the factory to the live radar**: in `execute_pair_scan`, evaluate SHADOW/DEMO/LIVE_SMALL/LIVE combinations' DSL setups and route via `dispatch_combination_signal` (SHADOW = log only). Without this the whole Phase 4/5 pipeline cannot ever graduate a strategy.
2. **Data pre-check before the LLM call**: skip pair×TF cells whose cached history is below the factory minimum, so no tokens are spent on proposals that will be `INSUFFICIENT_HISTORY`.
3. **LLM error budget**: 30% `LLM_ERROR` — log the error class, tighten the JSON schema/retry, and count failures against the daily budget visibly.
4. **Factory pass rate 0**: review thresholds vs data length (3y H1 should not be `INSUFFICIENT_DATA`); add a per-reason histogram to the heatmap.
5. **Operator DON'T rules all inactive**: either activate them or delete; today the generator gets no guidance.
6. **Review queue hygiene**: auto-expire `PENDING` proposals whose combination is `REJECTED`/`INSUFFICIENT_DATA`.
7. Retire one of the two saved-strategy vaults after migration.
