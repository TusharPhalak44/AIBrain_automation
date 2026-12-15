"""Portfolio Overlap & Net Currency Exposure Engine (AIBrain V4 Phase 2.4).

Extends static correlation group caps with:
1. Net currency exposure across all open FX positions (e.g. long EURUSD + short USDJPY
   + short USDCHF = -3 net USD exposure -> blocked at configurable cap, default 2).
2. Total open portfolio risk cap in USD and in R-multiples.
3. Optional rolling-return correlation cluster detection over multi-symbol price DataFrames.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple
import pandas as pd

from backend.app.core.instruments import get_symbol_spec

FX_CURRENCIES = ["EUR", "GBP", "USD", "JPY", "AUD", "CAD", "NZD", "CHF"]


def decompose_fx_symbol(symbol: str, direction: str) -> Optional[Tuple[str, str, str, str]]:
    """Decompose FX pair into (base, quote, long_ccy, short_ccy), or None if non-FX."""
    clean = symbol.rstrip("#").upper()
    for base in FX_CURRENCIES:
        if clean.startswith(base):
            quote = clean[len(base):]
            if quote in FX_CURRENCIES:
                if direction.upper() in ("BUY", "LONG"):
                    return base, quote, base, quote
                return base, quote, quote, base
    return None


def compute_net_currency_exposure(
    open_trades: Iterable[Any],
    proposed_symbol: Optional[str] = None,
    proposed_direction: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Compute signed net exposure per FX currency (+1 for each long, -1 for each short).
    Example: EURUSD BUY (-1 USD), USDJPY SELL (-1 USD), USDCHF SELL (-1 USD) => USD = -3.
    """
    current: Dict[str, int] = {c: 0 for c in FX_CURRENCIES}
    for t in open_trades:
        sym = getattr(t, "symbol", None) or (t.get("symbol") if isinstance(t, dict) else "")
        dir_val = getattr(t, "direction", None) or (t.get("direction") if isinstance(t, dict) else "")
        decomp = decompose_fx_symbol(str(sym), str(dir_val))
        if decomp:
            _, _, long_ccy, short_ccy = decomp
            current[long_ccy] = current.get(long_ccy, 0) + 1
            current[short_ccy] = current.get(short_ccy, 0) - 1

    after = dict(current)
    proposed_decomp = None
    if proposed_symbol and proposed_direction:
        proposed_decomp = decompose_fx_symbol(proposed_symbol, proposed_direction)
        if proposed_decomp:
            _, _, p_long, p_short = proposed_decomp
            after[p_long] = after.get(p_long, 0) + 1
            after[p_short] = after.get(p_short, 0) - 1

    non_zero_after = {k: v for k, v in after.items() if v != 0}
    max_ccy = None
    max_abs = 0
    for c, v in after.items():
        if abs(v) > max_abs:
            max_abs = abs(v)
            max_ccy = c

    return {
        "current": {k: v for k, v in current.items() if v != 0},
        "after_proposed": non_zero_after,
        "proposed_decomp": proposed_decomp,
        "max_abs_ccy": max_ccy,
        "max_abs_exposure": max_abs,
    }


def _estimate_trade_risk_usd(trade: Any, fallback_risk_usd: float = 0.0) -> float:
    """Estimate initial USD risk for an open trade from entry, initial_sl/sl, lots, and symbol spec."""
    try:
        sym = str(getattr(trade, "symbol", None) or (trade.get("symbol") if isinstance(trade, dict) else ""))
        entry = float(getattr(trade, "entry_price", 0.0) or (trade.get("entry_price", 0.0) if isinstance(trade, dict) else 0.0))
        sl = float(
            getattr(trade, "initial_sl", None)
            or getattr(trade, "sl", 0.0)
            or (trade.get("initial_sl") or trade.get("sl") or 0.0 if isinstance(trade, dict) else 0.0)
        )
        lots = float(getattr(trade, "initial_lots", None) or getattr(trade, "lots", 0.0) or (trade.get("lots", 0.0) if isinstance(trade, dict) else 0.0))
        if entry > 0 and sl > 0 and lots > 0:
            spec = get_symbol_spec(sym)
            if spec and spec.tick_size > 0 and spec.tick_value > 0:
                ticks = abs(entry - sl) / float(spec.tick_size)
                return round(ticks * float(spec.tick_value) * lots, 2)
    except Exception:
        pass
    return float(fallback_risk_usd)


def compute_open_portfolio_risk(
    open_trades: Iterable[Any],
    proposed_risk_usd: float = 0.0,
    proposed_risk_r: float = 1.0,
    default_trade_risk_usd: float = 0.0,
) -> Dict[str, float]:
    """Compute total open risk in USD and in R-units."""
    trades_list = list(open_trades)
    open_usd = sum(_estimate_trade_risk_usd(t, fallback_risk_usd=default_trade_risk_usd) for t in trades_list)
    open_r = float(len(trades_list))
    return {
        "open_positions": len(trades_list),
        "open_risk_usd": round(open_usd, 2),
        "projected_risk_usd": round(open_usd + max(0.0, float(proposed_risk_usd)), 2),
        "open_risk_r": round(open_r, 2),
        "projected_risk_r": round(open_r + max(0.0, float(proposed_risk_r)), 2),
    }


def compute_rolling_return_correlation_clusters(
    price_dfs: Dict[str, pd.DataFrame],
    threshold: float = 0.80,
    window: int = 48,
) -> Dict[str, Any]:
    """
    Compute rolling log/pct return correlation across provided symbol DataFrames
    and group symbols with |corr| >= threshold into clusters.
    """
    series_map: Dict[str, pd.Series] = {}
    for sym, df in (price_dfs or {}).items():
        if df is not None and len(df) >= max(10, window // 2) and "close" in df.columns:
            rets = pd.to_numeric(df["close"], errors="coerce").pct_change().dropna().tail(window)
            if len(rets) >= 8:
                series_map[sym.rstrip("#").upper()] = rets.reset_index(drop=True)

    if len(series_map) < 2:
        return {"correlations": {}, "clusters": []}

    ret_df = pd.DataFrame(series_map).dropna()
    if len(ret_df) < 8:
        return {"correlations": {}, "clusters": []}

    corr_mat = ret_df.corr()
    syms = list(corr_mat.columns)
    corrs: Dict[str, float] = {}
    adj: Dict[str, set] = {s: set() for s in syms}

    for i in range(len(syms)):
        for j in range(i + 1, len(syms)):
            s1, s2 = syms[i], syms[j]
            val = float(corr_mat.loc[s1, s2])
            if pd.isna(val):
                continue
            corrs[f"{s1}:{s2}"] = round(val, 4)
            if abs(val) >= threshold:
                adj[s1].add(s2)
                adj[s2].add(s1)

    visited = set()
    clusters: List[List[str]] = []
    for s in syms:
        if s in visited or not adj[s]:
            continue
        comp = []
        stack = [s]
        while stack:
            node = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            comp.append(node)
            stack.extend(adj[node] - visited)
        clusters.append(sorted(comp))

    return {"correlations": corrs, "clusters": clusters}


def check_portfolio_overlap(
    symbol: str,
    direction: str,
    open_trades: Iterable[Any],
    max_net_currency_exposure: int = 2,
    max_total_open_risk_usd: Optional[float] = None,
    max_total_open_risk_r: Optional[float] = None,
    proposed_risk_usd: float = 0.0,
    proposed_risk_r: float = 1.0,
    price_dfs: Optional[Dict[str, pd.DataFrame]] = None,
    correlation_threshold: float = 0.80,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Evaluate portfolio overlap checks beyond static bucket caps:
    1. Net currency exposure cap (default |net| <= 2 per currency).
    2. Total open risk cap in USD (when configured & > 0).
    3. Total open risk cap in R (when configured & > 0).
    4. Optional rolling-return correlation cluster overlap check.
    """
    trades_list = list(open_trades)
    ccy = compute_net_currency_exposure(
        trades_list,
        proposed_symbol=symbol,
        proposed_direction=direction,
    )
    risk = compute_open_portfolio_risk(
        trades_list,
        proposed_risk_usd=proposed_risk_usd,
        proposed_risk_r=proposed_risk_r,
    )
    details: Dict[str, Any] = {"currency_exposure": ccy, "open_risk": risk}

    # 1. Net FX currency exposure cap
    if ccy["proposed_decomp"] and max_net_currency_exposure > 0:
        for currency, net_val in ccy["after_proposed"].items():
            if abs(net_val) > int(max_net_currency_exposure):
                side = "LONG" if net_val > 0 else "SHORT"
                return (
                    False,
                    f"NET_CURRENCY_EXPOSURE_CAP: Adding {direction} {symbol} pushes net {currency} exposure to {net_val:+d} ({side}), exceeding cap ±{max_net_currency_exposure}",
                    details,
                )

    # 2. Total open risk in USD
    if max_total_open_risk_usd is not None and float(max_total_open_risk_usd) > 0:
        if risk["projected_risk_usd"] > float(max_total_open_risk_usd) + 1e-6:
            return (
                False,
                f"PORTFOLIO_OPEN_RISK_USD_CAP: Projected open risk ${risk['projected_risk_usd']:.2f} exceeds cap ${float(max_total_open_risk_usd):.2f}",
                details,
            )

    # 3. Total open risk in R
    if max_total_open_risk_r is not None and float(max_total_open_risk_r) > 0:
        if risk["projected_risk_r"] > float(max_total_open_risk_r) + 1e-6:
            return (
                False,
                f"PORTFOLIO_OPEN_RISK_R_CAP: Projected open risk {risk['projected_risk_r']:.2f}R exceeds cap {float(max_total_open_risk_r):.2f}R",
                details,
            )

    # 4. Optional rolling-return correlation cluster check
    if price_dfs:
        clust = compute_rolling_return_correlation_clusters(price_dfs, threshold=correlation_threshold)
        details["rolling_clusters"] = clust
        base_sym = symbol.rstrip("#").upper()
        for cluster in clust.get("clusters", []):
            if base_sym in cluster:
                for t in trades_list:
                    t_base = str(getattr(t, "symbol", "") or "").rstrip("#").upper()
                    t_dir = str(getattr(t, "direction", "") or "").upper()
                    if t_base in cluster and t_base != base_sym and t_dir == direction.upper():
                        return (
                            False,
                            f"ROLLING_CORRELATION_CLUSTER_CAP: {base_sym} shares high rolling-return cluster {cluster} with open {t_dir} {t_base}",
                            details,
                        )

    return True, "OK", details
