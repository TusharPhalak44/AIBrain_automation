DEFAULT_PARAMS = {
    "digits": 2,
    "asia_end_hour_utc": 7,
    "trade_until_hour_utc": 11,
    "atr_period": 14,
    "min_range_atr": 2.0,
    "max_range_atr": 10.0,
    "trend_ema": 200,
    "rr_tp1": 1.5,
    "rr_tp2": 3.0,
}


def evaluate(df, params):
    """
    GOLD# - London Open Asian-Range Breakout (SCALP). Recommended timeframe: M15.
    Builds today's Asian range (00:00-07:00 UTC). Between 07:00 and 11:00 UTC the
    first M15 close outside the range, in the direction of EMA200, triggers an entry.
    Stop = middle of the Asian range. TP1/TP2 = 1.5R / 3R.
    """
    dg = int(params.get("digits", 2))
    if "time" not in df.columns:
        return None
    d = df.tail(400)
    if len(d) < 250:
        return None
    t = pd.to_datetime(d["time"], utc=True)
    now = t.iloc[-1]
    h_end = int(params.get("asia_end_hour_utc", 7))
    if not (h_end <= now.hour < int(params.get("trade_until_hour_utc", 11))):
        return None
    today = t.dt.date == now.date()
    asia = d[(today & (t.dt.hour < h_end)).values]
    if len(asia) < 20:
        return None
    hi = float(asia["high"].max())
    lo = float(asia["low"].min())
    a = float(atr(d, period=int(params.get("atr_period", 14))).iloc[-1])
    if a <= 0:
        return None
    width = (hi - lo) / a
    if width < float(params.get("min_range_atr", 2.0)) or width > float(params.get("max_range_atr", 10.0)):
        return None
    session = d[(today & (t.dt.hour >= h_end)).values]
    if len(session) < 1:
        return None
    prior = session.iloc[:-1]
    if len(prior) > 0 and (float(prior["close"].max()) > hi or float(prior["close"].min()) < lo):
        return None  # only the first break of the day
    c = float(d["close"].iloc[-1])
    trend = float(ema(d["close"], int(params.get("trend_ema", 200))).iloc[-1])
    mid = (hi + lo) / 2.0
    r1 = float(params.get("rr_tp1", 1.5))
    r2 = float(params.get("rr_tp2", 3.0))
    if c > hi and c > trend:
        risk = c - mid
        return {"signal": "BUY", "mode": "SCALP", "entry": c, "sl": round(mid, dg),
                "tp1": round(c + risk * r1, dg), "tp2": round(c + risk * r2, dg),
                "reason": "London breakout above Asian range high, above EMA200"}
    if c < lo and c < trend:
        risk = mid - c
        return {"signal": "SELL", "mode": "SCALP", "entry": c, "sl": round(mid, dg),
                "tp1": round(c - risk * r1, dg), "tp2": round(c - risk * r2, dg),
                "reason": "London breakout below Asian range low, below EMA200"}
    return None
