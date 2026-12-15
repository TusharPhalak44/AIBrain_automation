DEFAULT_PARAMS = {
    "digits": 3,
    "donchian": 24,
    "atr_fast": 5,
    "atr_slow": 50,
    "expansion": 1.2,
    "trend_ema": 100,
    "atr_sl_mult": 1.5,
    "rr_tp1": 1.5,
    "rr_tp2": 3.0,
}


def evaluate(df, params):
    """
    USDJPY# - H1 Donchian-24 Breakout With Volatility Expansion (SWING). Recommended timeframe: H1. EXPERIMENTAL: lost money out-of-sample.
    Recommended timeframe: H1. USDJPY trends after volatility expands. Enter when
    the close breaks the prior 24-bar high/low, short-term ATR(5) is at least 1.2x
    ATR(50), and price is on the right side of EMA100. Stop = 1.5 ATR(50).
    TP1/TP2 = 1.5R / 3R.
    """
    dg = int(params.get("digits", 3))
    n = int(params.get("donchian", 24))
    d = df.tail(300)
    if len(d) < max(n, int(params.get("trend_ema", 100)), int(params.get("atr_slow", 50))) + 10:
        return None
    a_f = float(atr(d, period=int(params.get("atr_fast", 5))).iloc[-1])
    a_s = float(atr(d, period=int(params.get("atr_slow", 50))).iloc[-1])
    if a_s <= 0 or a_f < a_s * float(params.get("expansion", 1.2)):
        return None
    close = d["close"]
    c, pc = float(close.iloc[-1]), float(close.iloc[-2])
    hi = float(d["high"].iloc[-n - 1:-1].max())
    lo = float(d["low"].iloc[-n - 1:-1].min())
    trend = float(ema(close, int(params.get("trend_ema", 100))).iloc[-1])
    risk = a_s * float(params.get("atr_sl_mult", 1.5))
    r1 = float(params.get("rr_tp1", 1.5))
    r2 = float(params.get("rr_tp2", 3.0))
    if c > hi and pc <= hi and c > trend:
        return {"signal": "BUY", "mode": "SWING", "entry": c, "sl": round(c - risk, dg),
                "tp1": round(c + risk * r1, dg), "tp2": round(c + risk * r2, dg),
                "reason": "USDJPY 24h breakout with volatility expansion"}
    if c < lo and pc >= lo and c < trend:
        return {"signal": "SELL", "mode": "SWING", "entry": c, "sl": round(c + risk, dg),
                "tp1": round(c - risk * r1, dg), "tp2": round(c - risk * r2, dg),
                "reason": "USDJPY 24h breakdown with volatility expansion"}
    return None
