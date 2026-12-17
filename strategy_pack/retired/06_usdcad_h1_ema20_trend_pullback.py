DEFAULT_PARAMS = {
    "digits": 5,
    "fast_ema": 20,
    "mid_ema": 50,
    "slow_ema": 200,
    "atr_period": 14,
    "swing_bars": 6,
    "sl_atr_buffer": 0.5,
    "rr_tp1": 1.5,
    "rr_tp2": 3.0,
}


def evaluate(df, params):
    """
    USDCAD# - H1 Trend Pullback to EMA20 (SWING). Recommended timeframe: H1.
    Trades only when EMA20 > EMA50 > EMA200 (or the reverse). Waits for a bar that
    dips into EMA20 and closes back on the trend side with a candle in trend direction.
    Stop = last 6-bar swing extreme +/- 0.5 ATR. TP1/TP2 = 1.5R / 3R.
    """
    dg = int(params.get("digits", 5))
    d = df.tail(500)
    if len(d) < int(params.get("slow_ema", 200)) + 20:
        return None
    close = d["close"]
    e1 = ema(close, int(params.get("fast_ema", 20)))
    e2 = ema(close, int(params.get("mid_ema", 50)))
    e3 = ema(close, int(params.get("slow_ema", 200)))
    a = float(atr(d, period=int(params.get("atr_period", 14))).iloc[-1])
    if a <= 0:
        return None
    c = float(close.iloc[-1])
    o = float(d["open"].iloc[-1])
    lo = float(d["low"].iloc[-1])
    hi = float(d["high"].iloc[-1])
    f, m, s = float(e1.iloc[-1]), float(e2.iloc[-1]), float(e3.iloc[-1])
    n = int(params.get("swing_bars", 6))
    buf = a * float(params.get("sl_atr_buffer", 0.5))
    r1 = float(params.get("rr_tp1", 1.5))
    r2 = float(params.get("rr_tp2", 3.0))
    if f > m > s and lo <= f and c > f and c > o:
        sl = float(d["low"].iloc[-n:].min()) - buf
        risk = c - sl
        if risk <= 0 or risk > 4 * a:
            return None
        return {"signal": "BUY", "mode": "SWING", "entry": c, "sl": round(sl, dg),
                "tp1": round(c + risk * r1, dg), "tp2": round(c + risk * r2, dg),
                "reason": "USDCAD# H1 uptrend pullback to EMA20 rejected"}
    if f < m < s and hi >= f and c < f and c < o:
        sl = float(d["high"].iloc[-n:].max()) + buf
        risk = sl - c
        if risk <= 0 or risk > 4 * a:
            return None
        return {"signal": "SELL", "mode": "SWING", "entry": c, "sl": round(sl, dg),
                "tp1": round(c - risk * r1, dg), "tp2": round(c - risk * r2, dg),
                "reason": "USDCAD# H1 downtrend pullback to EMA20 rejected"}
    return None
