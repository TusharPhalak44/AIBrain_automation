DEFAULT_PARAMS = {
    "digits": 2,
    "fast_ema": 50,
    "slow_ema": 200,
    "rsi_period": 14,
    "rsi_dip": 45,
    "rsi_pop": 55,
    "atr_period": 14,
    "atr_sl_mult": 1.5,
    "rr_tp1": 1.5,
    "rr_tp2": 3.0,
}


def evaluate(df, params):
    """
    ETHUSD# - H1 Trend RSI Pullback (SWING). Recommended timeframe: H1. EXPERIMENTAL: lost money out-of-sample.
    Ethereum trends in waves. In an EMA50 > EMA200 trend, buy when
    RSI(14) crosses back above 45 after a dip (reverse for shorts below 55).
    Stop = 1.5 ATR. TP1/TP2 = 1.5R / 3R. 
    """
    dg = int(params.get("digits", 2))
    d = df.tail(500)
    if len(d) < int(params.get("slow_ema", 200)) + 10:
        return None
    close = d["close"]
    f = float(ema(close, int(params.get("fast_ema", 50))).iloc[-1])
    s = float(ema(close, int(params.get("slow_ema", 200))).iloc[-1])
    r = rsi(close, int(params.get("rsi_period", 14)))
    r0, rp = float(r.iloc[-1]), float(r.iloc[-2])
    a = float(atr(d, period=int(params.get("atr_period", 14))).iloc[-1])
    if a <= 0:
        return None
    c = float(close.iloc[-1])
    risk = a * float(params.get("atr_sl_mult", 1.5))
    t1 = float(params.get("rr_tp1", 1.5))
    t2 = float(params.get("rr_tp2", 3.0))
    dip = float(params.get("rsi_dip", 45))
    pop = float(params.get("rsi_pop", 55))
    if f > s and c > f and rp < dip <= r0:
        return {"signal": "BUY", "mode": "SWING", "entry": c, "sl": round(c - risk, dg),
                "tp1": round(c + risk * t1, dg), "tp2": round(c + risk * t2, dg),
                "reason": "ETH uptrend RSI pullback resumed"}
    if f < s and c < f and rp > pop >= r0:
        return {"signal": "SELL", "mode": "SWING", "entry": c, "sl": round(c + risk, dg),
                "tp1": round(c - risk * t1, dg), "tp2": round(c - risk * t2, dg),
                "reason": "ETH downtrend RSI bounce failed"}
    return None
