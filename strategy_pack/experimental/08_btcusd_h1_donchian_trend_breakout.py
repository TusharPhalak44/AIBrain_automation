DEFAULT_PARAMS = {
    "digits": 2,
    "donchian": 20,
    "trend_ema": 100,
    "atr_period": 14,
    "atr_sl_mult": 2.0,
    "rr_tp1": 1.5,
    "rr_tp2": 3.0,
}


def evaluate(df, params):
    """
    BTCUSD# - H1 Donchian-20 Trend Breakout (SWING). Recommended timeframe: H1. EXPERIMENTAL: lost money out-of-sample.
    Buys a close above the prior 20-bar high only while
    price is above EMA100 (and the reverse for shorts). Stop = 2x ATR.
    """
    dg = int(params.get("digits", 2))
    n = int(params.get("donchian", 20))
    d = df.tail(400)
    if len(d) < max(n, int(params.get("trend_ema", 100))) + 5:
        return None
    close = d["close"]
    a = float(atr(d, period=int(params.get("atr_period", 14))).iloc[-1])
    trend = float(ema(close, int(params.get("trend_ema", 100))).iloc[-1])
    hi = float(d["high"].iloc[-n - 1:-1].max())
    lo = float(d["low"].iloc[-n - 1:-1].min())
    c = float(close.iloc[-1])
    pc = float(close.iloc[-2])
    if a <= 0:
        return None
    risk = a * float(params.get("atr_sl_mult", 2.0))
    r1 = float(params.get("rr_tp1", 1.5))
    r2 = float(params.get("rr_tp2", 3.0))
    if c > hi and pc <= hi and c > trend:
        return {"signal": "BUY", "mode": "SWING", "entry": c, "sl": round(c - risk, dg),
                "tp1": round(c + risk * r1, dg), "tp2": round(c + risk * r2, dg),
                "reason": "BTCUSD# Donchian high breakout above EMA100"}
    if c < lo and pc >= lo and c < trend:
        return {"signal": "SELL", "mode": "SWING", "entry": c, "sl": round(c + risk, dg),
                "tp1": round(c - risk * r1, dg), "tp2": round(c - risk * r2, dg),
                "reason": "BTCUSD# Donchian low breakout below EMA100"}
    return None
