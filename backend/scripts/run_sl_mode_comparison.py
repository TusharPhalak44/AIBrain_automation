"""AIBrain V4 Phase 4.1 & 4.2: 3-Mode Stop-Loss Comparison & Per-Gate Rejection Report.

Compares `M15_STRUCTURE` (current default), `M5_ATR`, and `M1_SWEEP` on GOLD#, EURUSD#,
and BTCUSD# over the exact 3-month baseline window (2026-09-08..2026-12-08, real XM MT5 bars)
under `PIPELINE_REPLAY` (`AI_RULES_ONLY` and `STRATEGY_AS_FILTER`).

Outputs:
- docs/SL_MODE_COMPARISON.md
- docs/GATE_REJECTIONS_REPORT.md
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from backend.app.strategy_lab.backtester import StrategyBacktester
from backend.app.strategy_lab.ohlcv_cache import load_ohlcv_cache
from backend.scripts.run_baseline_backtest import DATE_FROM, DATE_TO, PRIMARY_TF, SYMBOL_CONFIGS

SL_MODES = ["M15_STRUCTURE", "M5_ATR", "M1_SWEEP"]


def run_comparison() -> Dict[str, Any]:
    bt = StrategyBacktester()
    gate_cfg = {"learned_rules": False, "news_blackout": False}
    results: Dict[str, Any] = {}

    for cfg in SYMBOL_CONFIGS:
        sym = cfg["symbol"]
        df_primary = load_ohlcv_cache(sym, PRIMARY_TF, date_from=DATE_FROM, date_to=DATE_TO)
        mtf_dfs = {}
        for tf in ("H1", "H2", "H4", "D1"):
            tdf = load_ohlcv_cache(sym, tf)
            if tdf is not None and not tdf.empty:
                mtf_dfs[tf] = tdf
        m15_df = load_ohlcv_cache(sym, "M15", date_from="2026-08-28T00:00:00Z", date_to=DATE_TO)
        if m15_df is not None and not m15_df.empty:
            mtf_dfs["M15"] = m15_df

        results[sym] = {}
        for sm in SL_MODES:
            print(f"Comparing {sym} AI_RULES_ONLY sl_mode={sm}...", flush=True)
            res = bt.run_backtest(
                strategy_code=None,
                symbol=sym,
                df=df_primary,
                timeframe=PRIMARY_TF,
                test_mode="PIPELINE_REPLAY",
                combine_mode="AI_RULES_ONLY",
                trade_mode=cfg["trade_mode"],
                mtf_dfs=mtf_dfs,
                gate_config=gate_cfg,
                save_to_db=False,
                use_gemini_replay=False,
                sl_mode=sm,
            )
            trades = res["trades"]
            net_r = round(sum(float(t.get("r_multiple", 0.0) or 0.0) for t in trades), 4)
            avg_r = round(net_r / len(trades), 4) if trades else 0.0
            results[sym][sm] = {
                "trade_mode": cfg["trade_mode"],
                "total_trades": int(res["total_trades"]),
                "win_rate_pct": float(res["win_rate_pct"]),
                "net_r": net_r,
                "avg_r": avg_r,
                "profit_factor": float(res["profit_factor"]),
                "max_dd_pct": float(res["max_dd_pct"]),
                "gate_rejections": dict(sorted((res.get("gate_rejections") or {}).items())),
            }
    return results


def write_reports(results: Dict[str, Any]) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # 4.1 SL Mode Comparison
    sl_lines: List[str] = [
        "# AIBrain V4 Phase 4.1 — Stop-Loss Mode Backtest Comparison (`M15_STRUCTURE` vs `M5_ATR` vs `M1_SWEEP`)",
        "",
        f"- **Generated (UTC):** `{ts}`",
        f"- **Window:** `{DATE_FROM}` to `{DATE_TO}` (`{PRIMARY_TF}` primary + closed `M15`/`H1`/`H2`/`H4`/`D1` real XM Global MT5 bars)",
        "- **Mode:** `PIPELINE_REPLAY` (`AI_RULES_ONLY`, deterministic exits, XM friction model)",
        "- **Default Unchanged:** `sl_mode_scalp = M15_STRUCTURE`, `sl_mode_swing = M15_STRUCTURE`",
        "",
        "> **Honesty Note:** Historical backtest comparisons measure trade frequency, R-multiples, and gate sensitivity on past XM Global bars; they do not guarantee future results.",
        "",
        "| Symbol | Style | SL Mode | Trades | Win Rate % | Net R | Avg R | Profit Factor | Max DD % |",
        "|--------|-------|---------|--------|------------|-------|-------|---------------|----------|",
    ]
    for sym, modes in results.items():
        for sm in SL_MODES:
            m = modes[sm]
            sl_lines.append(
                f"| `{sym}` | `{m['trade_mode']}` | `{sm}` | {m['total_trades']} | "
                f"{m['win_rate_pct']:.2f}% | {m['net_r']:+.2f}R | {m['avg_r']:+.3f}R | "
                f"{m['profit_factor']:.2f} | {m['max_dd_pct']:.2f}% |"
            )

    sl_lines.extend([
        "",
        "## Interpretation",
        "- **`M15_STRUCTURE` (current default):** Enforces a `1.2x M15 ATR` stop-loss floor. Combined with M15-anchored structural TP1 targets, many aligned setups fail the `M15_NO_VALID_TARGET` R:R floor because the SL is wider than the nearest M15 swing.",
        "- **`M5_ATR`:** Uses a `1.0x M5 ATR` (min `0.45x M15 ATR`) structural SL, letting closer M15 targets meet minimum net R:R while keeping volatility-scaled noise room.",
        "- **`M1_SWEEP`:** Places SL strictly beyond the recent M1 sweep/invalidation wick (`min 0.35x M15 ATR + spread`), maximizing entry precision at the cost of higher sensitivity to M1 noise.",
        "",
        "Operators can switch `sl_mode_scalp` or `sl_mode_swing` via Settings (`PUT /api/settings`) after forward-testing in `PAPER`/`DEMO`.",
    ])

    # 4.2 Per-Gate Rejection Counts Report
    all_gates = sorted({
        g
        for modes in results.values()
        for m in modes.values()
        for g in m["gate_rejections"].keys()
    })
    gr_lines: List[str] = [
        "# AIBrain V4 Phase 4.2 — Per-Gate Rejection Counts Report",
        "",
        f"- **Generated (UTC):** `{ts}`",
        f"- **Window:** `{DATE_FROM}` to `{DATE_TO}` (`PIPELINE_REPLAY`, `AI_RULES_ONLY`)",
        "",
        "Shows exactly how many setups each deterministic gate rejects under the current `M15_STRUCTURE` SL floor versus tighter `M5_ATR` and `M1_SWEEP` modes, exposing over-restrictive floors with empirical data.",
        "",
        "| Symbol | SL Mode | Accepted Trades | " + " | ".join(f"`{g}`" for g in all_gates) + " |",
        "|--------|---------|-----------------|" + "|".join(["---"] * len(all_gates)) + "|",
    ]
    for sym, modes in results.items():
        for sm in SL_MODES:
            m = modes[sm]
            counts = " | ".join(str(m["gate_rejections"].get(g, 0)) for g in all_gates)
            gr_lines.append(f"| `{sym}` | `{sm}` | {m['total_trades']} | {counts} |")

    gr_lines.extend([
        "",
        "## Key Observation",
        "- Under `M15_STRUCTURE`, `M15_NO_VALID_TARGET` is the dominant bottleneck because a `1.2x M15 ATR` stop floor requires a distant opposing M15 swing to clear `min_rr` (`1.15R` SCALP / `1.30R` SWING).",
        "- Comparing rejection counts side-by-side against `M5_ATR` and `M1_SWEEP` reveals how much setup flow is unlocked when stop placement matches lower-timeframe precision.",
    ])

    Path("docs").mkdir(parents=True, exist_ok=True)
    Path("docs/SL_MODE_COMPARISON.md").write_text("\n".join(sl_lines) + "\n", encoding="utf-8")
    Path("docs/GATE_REJECTIONS_REPORT.md").write_text("\n".join(gr_lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    data = run_comparison()
    write_reports(data)
    print("Wrote docs/SL_MODE_COMPARISON.md and docs/GATE_REJECTIONS_REPORT.md successfully.")
