"""Deterministic 3-month PIPELINE_REPLAY baseline backtest runner (AIBrain V4 Phase 0.4).

Runs PIPELINE_REPLAY across all 4 combine modes (STRATEGY_ONLY, AI_RULES_ONLY,
STRATEGY_AS_TRIGGER, STRATEGY_AS_FILTER) on GOLD#, EURUSD#, and BTCUSD# over the
exact same 3-month window using real cached XM Global MT5 OHLCV bars.

Outputs:
- docs/BASELINE_BACKTEST.md
- docs/baseline_backtest_snapshot.json
"""

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, List

from backend.app.strategy_lab.backtester import StrategyBacktester
from backend.app.strategy_lab.builtin_strategies import (
    STRATEGY_CRYPTO_VOLATILITY_SQUEEZE,
    STRATEGY_LIQUIDITY_SWEEP_FVG,
    STRATEGY_SESSION_BREAKOUT,
)
from backend.app.strategy_lab.ohlcv_cache import load_ohlcv_cache

DATE_FROM = "2026-09-08T00:00:00Z"
DATE_TO = "2026-12-08T00:00:00Z"
PRIMARY_TF = "H1"
COMBINE_MODES = [
    "STRATEGY_ONLY",
    "AI_RULES_ONLY",
    "STRATEGY_AS_TRIGGER",
    "STRATEGY_AS_FILTER",
]

SYMBOL_CONFIGS: List[Dict[str, Any]] = [
    {
        "symbol": "GOLD#",
        "strategy_name": "Liquidity Sweep + FVG Reversal",
        "strategy_code": STRATEGY_LIQUIDITY_SWEEP_FVG,
        "trade_mode": "SCALP",
    },
    {
        "symbol": "EURUSD#",
        "strategy_name": "London & NY Session Breakout",
        "strategy_code": STRATEGY_SESSION_BREAKOUT,
        "trade_mode": "SCALP",
    },
    {
        "symbol": "BTCUSD#",
        "strategy_name": "24/7 Crypto Volatility Squeeze",
        "strategy_code": STRATEGY_CRYPTO_VOLATILITY_SQUEEZE,
        "trade_mode": "SWING",
    },
]


def run_all_baselines(gate_config_override: Dict[str, Any] | None = None) -> Dict[str, Any]:
    bt = StrategyBacktester()
    gate_cfg = {"learned_rules": False, "news_blackout": False}
    if gate_config_override:
        gate_cfg.update(gate_config_override)

    snapshot: Dict[str, Any] = {
        "window": {"date_from": DATE_FROM, "date_to": DATE_TO, "primary_tf": PRIMARY_TF},
        "test_mode": "PIPELINE_REPLAY",
        "gate_config": gate_cfg,
        "symbols": {},
    }

    for cfg in SYMBOL_CONFIGS:
        sym = cfg["symbol"]
        df_primary = load_ohlcv_cache(sym, PRIMARY_TF, date_from=DATE_FROM, date_to=DATE_TO)
        if df_primary is None or df_primary.empty:
            raise RuntimeError(f"Missing cached {PRIMARY_TF} data for {sym} in {DATE_FROM}..{DATE_TO}")

        mtf_dfs = {}
        # Load real cached HTF views (with warmup before DATE_FROM so H4/H2/H1/D1 have >=25 closed bars)
        for tf in ("H1", "H2", "H4", "D1"):
            tf_df = load_ohlcv_cache(sym, tf)
            if tf_df is not None and not tf_df.empty:
                mtf_dfs[tf] = tf_df
        # For M15, slice from 10 days before DATE_FROM through DATE_TO (~4,500 bars max; still 100% exact)
        m15_df = load_ohlcv_cache(sym, "M15", date_from="2026-08-28T00:00:00Z", date_to=DATE_TO)
        if m15_df is not None and not m15_df.empty:
            mtf_dfs["M15"] = m15_df

        sym_res: Dict[str, Any] = {
            "strategy_name": cfg["strategy_name"],
            "trade_mode": cfg["trade_mode"],
            "bars": int(len(df_primary)),
            "data_start_utc": str(df_primary["time"].iloc[0]),
            "data_end_utc": str(df_primary["time"].iloc[-1]),
            "modes": {},
        }

        for cm in COMBINE_MODES:
            print(f"Running {sym} {cm} ({len(df_primary)} {PRIMARY_TF} bars)...", flush=True)
            res = bt.run_backtest(
                strategy_code=cfg["strategy_code"] if cm != "AI_RULES_ONLY" else None,
                symbol=sym,
                df=df_primary,
                timeframe=PRIMARY_TF,
                test_mode="PIPELINE_REPLAY",
                combine_mode=cm,
                trade_mode=cfg["trade_mode"],
                mtf_dfs=mtf_dfs,
                gate_config=gate_cfg,
                save_to_db=False,
                use_gemini_replay=False,
            )
            trades = res["trades"]
            net_r = round(sum(float(t.get("r_multiple", 0.0) or 0.0) for t in trades), 4)
            sym_res["modes"][cm] = {
                "total_trades": int(res["total_trades"]),
                "win_trades": int(res["win_trades"]),
                "loss_trades": int(res["loss_trades"]),
                "win_rate_pct": float(res["win_rate_pct"]),
                "profit_factor": float(res["profit_factor"]),
                "net_r": net_r,
                "expectancy_r": float(res["expectancy_r"]),
                "net_pnl_usd": float(res["net_pnl_usd"]),
                "max_dd_pct": float(res["max_dd_pct"]),
                "avg_hold_minutes": float(res["avg_hold_minutes"]),
                "gate_rejections": dict(sorted((res.get("gate_rejections") or {}).items())),
                "trades": [
                    {
                        "trade_id": t["trade_id"],
                        "direction": t["direction"],
                        "entry_time": t["entry_time"],
                        "exit_time": t["exit_time"],
                        "entry_price": round(float(t["entry_price"]), 5),
                        "exit_price": round(float(t["exit_price"]), 5),
                        "sl": round(float(t["sl"]), 5),
                        "tp1": round(float(t["tp1"]), 5),
                        "tp2": round(float(t["tp2"]), 5),
                        "lots": float(t["lots"]),
                        "net_pnl": float(t["net_pnl"]),
                        "r_multiple": float(t["r_multiple"]),
                        "exit_reason": t["exit_reason"],
                    }
                    for t in trades
                ],
            }

        snapshot["symbols"][sym] = sym_res
    return snapshot


def render_markdown(snapshot: Dict[str, Any]) -> str:
    lines: List[str] = [
        "# AIBrain V4 Phase 0.4 — Baseline Backtest Report (`PIPELINE_REPLAY`)",
        "",
        f"- **Generated (UTC):** `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}`",
        f"- **Window:** `{snapshot['window']['date_from']}` to `{snapshot['window']['date_to']}` (3 months, real XM Global MT5 cached bars)",
        f"- **Primary Timeframe:** `{snapshot['window']['primary_tf']}` (with real `M15`, `H1`, `H2`, `H4`, `D1` views via closed-bar `_slice_closed`)",
        f"- **Test Mode:** `{snapshot['test_mode']}` (exact `PositionManager` 4-tier HWM + 70% partial + M15 runner trail exits, XM fee/spread/swap model)",
        f"- **Deterministic Parity Config:** `learned_rules=False`, `news_blackout=False`, `use_gemini_replay=False` (eliminates live DB rule/news drift so Phase 1 parity is exact)",
        "- **Machine-Readable Snapshot:** `docs/baseline_backtest_snapshot.json`",
        "",
        "> **Honesty Note:** These figures are historical backtest measurements on XM Global MT5 DEMO bars used as a deterministic regression/parity baseline for Phase 1 refactoring. Historical results do not guarantee future performance.",
        "",
        "## Summary Matrix",
        "",
        "| Symbol | Strategy | Combine Mode | Trades | Win Rate % | Net R | Expectancy R | Profit Factor | Net PnL ($) | Max DD % |",
        "|--------|----------|--------------|--------|------------|-------|--------------|---------------|-------------|----------|",
    ]

    for sym, sdata in snapshot["symbols"].items():
        for cm in COMBINE_MODES:
            m = sdata["modes"][cm]
            lines.append(
                f"| `{sym}` | {sdata['strategy_name']} | `{cm}` | {m['total_trades']} | "
                f"{m['win_rate_pct']:.2f}% | {m['net_r']:+.2f}R | {m['expectancy_r']:+.2f}R | "
                f"{m['profit_factor']:.2f} | ${m['net_pnl_usd']:+.2f} | {m['max_dd_pct']:.2f}% |"
            )

    lines.append("")
    lines.append("## Per-Symbol Gate Rejections & Trade Logs")
    lines.append("")

    for sym, sdata in snapshot["symbols"].items():
        lines.append(f"### `{sym}` ({sdata['bars']} `{PRIMARY_TF}` bars: `{sdata['data_start_utc']}` -> `{sdata['data_end_utc']}`)")
        lines.append("")
        for cm in COMBINE_MODES:
            m = sdata["modes"][cm]
            lines.append(f"#### `{sym}` — `{cm}`")
            lines.append(
                f"- **Metrics:** {m['total_trades']} trades ({m['win_trades']}W / {m['loss_trades']}L), "
                f"Win Rate {m['win_rate_pct']:.2f}%, Net R {m['net_r']:+.2f}R, PF {m['profit_factor']:.2f}, "
                f"Net PnL ${m['net_pnl_usd']:+.2f}, Max DD {m['max_dd_pct']:.2f}%"
            )
            rej = m["gate_rejections"]
            if rej:
                rej_str = ", ".join(f"`{k}`: {v}" for k, v in rej.items())
                lines.append(f"- **Gate Rejections:** {rej_str}")
            else:
                lines.append("- **Gate Rejections:** None")
            if m["trades"]:
                lines.append("")
                lines.append("| # | Dir | Entry Time | Exit Time | Entry | Exit | R | Net PnL | Reason |")
                lines.append("|---|-----|------------|-----------|-------|------|---|---------|--------|")
                for t in m["trades"][:25]:
                    lines.append(
                        f"| {t['trade_id']} | {t['direction']} | `{t['entry_time'][:16]}` | `{t['exit_time'][:16]}` | "
                        f"{t['entry_price']} | {t['exit_price']} | {t['r_multiple']:+.2f}R | ${t['net_pnl']:+.2f} | `{t['exit_reason']}` |"
                    )
                if len(m["trades"]) > 25:
                    lines.append(f"| ... | ... | *(+{len(m['trades']) - 25} more trades in `docs/baseline_backtest_snapshot.json`)* | | | | | | |")
            lines.append("")

    return "\n".join(lines) + "\n"


def main() -> None:
    snap = run_all_baselines()
    docs_dir = Path("docs")
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "baseline_backtest_snapshot.json").write_text(
        json.dumps(snap, indent=2), encoding="utf-8"
    )
    (docs_dir / "BASELINE_BACKTEST.md").write_text(
        render_markdown(snap), encoding="utf-8"
    )
    for sym, sdata in snap["symbols"].items():
        for cm in COMBINE_MODES:
            m = sdata["modes"][cm]
            print(
                f"{sym:8s} {cm:20s} trades={m['total_trades']:3d} "
                f"net_r={m['net_r']:+7.2f} pf={m['profit_factor']:5.2f} "
                f"wr={m['win_rate_pct']:5.1f}% dd={m['max_dd_pct']:5.2f}%"
            )


if __name__ == "__main__":
    main()
