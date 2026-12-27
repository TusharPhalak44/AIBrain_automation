# Breakout-retest strategies in the Strategy Lab

## Rules of a strategy

- **Entry:** a candle closes beyond the highest high (or lowest low) of the last N candles. The first pullback to that
  level within `retest_bars`, closing back in the breakout direction, is the entry. A second touch is ignored.
- **Indicators:** each strategy stands alone and is never mixed with the four base setups (owner decision, 22 Dec 2026).
  Its own confirmation is one of four styles that take turns: price only, trend (EMA, ADX), momentum (candle body, RSI) or
  volume (volume spike, ADX).
- **Targets (`SWING_LADDER`):** the next 3 to 5 swing levels beyond the entry. An equal part closes at each one. After
  target 1 the stop moves to break-even plus costs, then follows one target behind. At the minimum lot nothing can be
  split, so only the stop moves.

## Path of a strategy

1. Create (AI, or a built-in template when the AI is unavailable).
2. In-sample backtest on about 3 years of XM bars with real costs.
3. Walk-forward test on unseen periods, with statistical corrections for the number of ideas tried.
4. Drawdown, monthly concentration, parameter stability and cost stress checks, then one run on the sealed holdout.
5. PASS: `BACKTEST_PASSED` moves to `DEMO` automatically (`auto_demo_enabled`, DEMO account only).
   Positive but unproven: `PROBATION` at 0.25x risk, minimum lot, one open trade (the $ cap per trade is scaled too).
6. Retired after 20 closed DEMO trades with a negative average.

## Settings

`ai_research_config.research_focus` (`ALL` or `BREAKOUT_RETEST`) and `auto_demo_enabled`, both in the Strategy Lab under
"What the AI works on".

## Fixed along the way

- Each H4 candle was stored twice, one hour apart. The copy is now dropped when bars are loaded (files are unchanged).
- Lab trades were managed live with the default exits instead of the ones they were backtested with.
- The live signal check used fewer bars than the backtest, and a different timeframe's ATR for the minimum stop.
- Pausing or retiring a strategy did not stop it from sending orders.
- An idea tested on one market was refused as a duplicate on every other market.
- Factory stage 4 judged each candidate on another candidate's plan rejections.
- Every Lab signal was refused with `BLOCKED_HTF_COUNTER_TREND`: the dispatch step never handed the trend to that check,
  so it always read "neutral". No Lab strategy could trade before 23 Dec 2026.
  `test_lab_signal_becomes_a_recorded_demo_trade` covers the path from signal to recorded trade.
- When Gemini could not be reached, research retried the same market every hour and tested nothing. Built-in retest
  strategies are now tested during the outage, and the AI is tried again when its waiting time ends.
- The terminal can run without a broker connection, which freezes prices. The watchdog now records this as `BROKER_LINK`
  after 2 minutes, shows MT5 as offline and sends an alert.

## Known limit

Live orders must follow a clear H4/H1 trend. The factory backtest only applies the trend filter a strategy asks for, so a
strategy without one trades less often live than in its backtest.

The minimum gold and silver lot can risk more than the account's risk setting allows. The lot sizer then refuses the
order (`RISK_REJECTED`), and the strategy card shows "Too large for your account right now".
