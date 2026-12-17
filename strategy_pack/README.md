# Strategy Pack for the Python Strategy Sandbox

11 ready-to-paste strategies for the enabled XM pairs. Every file passes the sandbox's
`validate_strategy_ast` check and was backtested with the app's own `StrategyBacktester`
(`STRATEGY_ONLY`, `ACCOUNT_100`, legacy exit model: SL, TP1 → stop to breakeven, TP2).
Nothing was saved to the database and no live settings were changed.

How to use: open Strategy Lab → Python Strategy Sandbox, paste a file, Validate AST, save,
then backtest on the timeframe given in the file name. Only `validated/` cleared the test below.

## Results (net of spread and swap, in R = multiples of the initial risk)

In-sample = first 70% of bars, out-of-sample (OOS) = last 30%. Strategies were picked
using in-sample results only; OOS was then run once to check them.

| # | File | Pair / TF | IS trades | IS PF | IS exp. | OOS trades | OOS win % | OOS PF | OOS exp. |
|---|------|-----------|----------:|------:|--------:|-----------:|----------:|-------:|---------:|
| 1 | validated/01_gold_m15_london_asian_breakout | GOLD# M15 | 37 | 1.40 | +0.28R | 20 | 30% | 1.22 | +0.16R |
| 2 | validated/02_gold_h1_ema20_trend_pullback | GOLD# H1 | 99 | 1.17 | +0.13R | 31 | 39% | 1.84 | +0.53R |
| 3 | validated/03_gold_h1_donchian_trend_breakout | GOLD# H1 | 135 | 1.21 | +0.15R | 62 | 32% | 1.38 | +0.27R |
| 4 | retired/04_silver_h1_ema20_trend_pullback | SILVER# H1 | 138 | 0.81 | −0.13R | — | — | — | RETIRED (3y IS PF 0.81 < 1.0) |
| 5 | retired/05_silver_h1_donchian_trend_breakout | SILVER# H1 | 226 | 0.85 | −0.10R | — | — | — | RETIRED (3y IS PF 0.85 < 1.0) |
| 6 | retired/06_usdcad_h1_ema20_trend_pullback | USDCAD# H1 | 217 | 0.68 | −0.22R | — | — | — | RETIRED (3y IS PF 0.68 < 1.0) |
| 7 | retired/07_usdcad_h1_donchian_trend_breakout | USDCAD# H1 | 302 | 0.76 | −0.17R | — | — | — | RETIRED (3y IS PF 0.76 < 1.0) |
| 8 | experimental/08_btcusd_h1_donchian_trend_breakout | BTCUSD# H1 | 141 | 1.19 | +0.10R | 68 | 16% | 0.92 | −0.05R |
| 9 | experimental/09_ethusd_h1_trend_rsi_pullback | ETHUSD# H1 | 81 | 1.24 | +0.16R | 25 | 20% | 0.71 | −0.23R |
| 10 | experimental/10_usdjpy_h1_donchian_atr_expansion | USDJPY# H1 | 87 | 1.13 | +0.10R | 33 | 24% | 0.82 | −0.15R |
| 11 | experimental/11_oilcash_h1_donchian_atr_expansion | OILCash# H1 | 131 | 1.26 | +0.15R | 45 | 18% | 0.76 | −0.16R |

**No strategy found** for EURUSD#, GBPUSD#, AUDUSD#, GBPJPY#, SOLUSD#, XRPUSD#: every
candidate lost money in-sample after costs, so none is included. SOL and XRP spreads on XM
are a large share of a normal stop, which kills short-term crypto systems.

Data: real XM MT5 bars read from the running demo terminal (read-only), converted from
server time to UTC. GOLD/SILVER/OIL/FX H1 run Aug 2025 → 14 Dec 2026; crypto Jan 2026 →;
GOLD M15 Feb 2026 →.

## Read this before trusting the numbers

- **Small samples.** OOS has 20–65 trades per strategy. A PF of 1.2–1.5 on that many trades
  is well within luck. Treat `validated/` as "worth demo-testing", not "proven profitable".
- **Selection bias.** About 4 templates × 13 pairs × 2–3 timeframes were tried. Some winners
  will be lucky picks. Forward-test on DEMO before any live use.
- **Win rates are low (30–40%).** The edge comes from TP2 at 3R after moving the stop to
  breakeven at TP1, so expect long losing streaks.
- **Exit model.** Results use the backtester's legacy STRATEGY_ONLY exits. Live trading uses
  PositionManager (70% partial, runner trail), and the live gate chain will filter some
  signals, so live results will differ. Try `PIPELINE_REPLAY` in Strategy Lab as well.
- **$100 account / margin.** At $100 the backtester forces 0.01 lots and its margin ceiling
  rejects many trades. For these tests the margin check was disabled (leverage set very high),
  and results are measured in R, not dollars.
- **Swap correction.** MT5 quotes these swaps in points (`swap_mode = 1`). The app's
  `xm_fee_model.calculate_swap` charges the raw number as USD per lot, which overstates
  crypto swap about 100× (BTC), overstates JPY-pair swap about 1.6×, and understates silver
swap 5×. The R figures above
  re-price swap as points × tick value. In-app backtests will show the crypto ones much worse
  until that is fixed.
