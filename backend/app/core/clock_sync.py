"""IST & Broker Server Clock Engine.

Provides timezone-aware UTC timestamps, Indian Standard Time (IST) formatting,
and dynamic broker server UTC offset calculation for XM MT5 (GMT+2 / GMT+3).
"""

from datetime import datetime, timezone, timedelta
from typing import Optional
from zoneinfo import ZoneInfo
from backend.app.core.config import settings

IST_ZONE = ZoneInfo(settings.DISPLAY_TIMEZONE)  # Asia/Kolkata


def now_utc() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(timezone.utc)


def now_ist() -> datetime:
    """Return current datetime converted to IST."""
    return now_utc().astimezone(IST_ZONE)


def to_ist(utc_dt: Optional[datetime]) -> Optional[datetime]:
    """Convert any datetime (assumed UTC if naive) to IST."""
    if utc_dt is None:
        return None
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    return utc_dt.astimezone(IST_ZONE)


def to_ist_str(utc_dt: Optional[datetime], fmt: str = "%d %b %Y, %I:%M:%S %p IST") -> str:
    """Format a UTC datetime into clean human-readable IST string."""
    if utc_dt is None:
        return "-"
    ist_dt = to_ist(utc_dt)
    return ist_dt.strftime(fmt)


def compute_broker_offset_sec(tick_time_epoch: Optional[int] = None, system_utc_epoch: Optional[int] = None) -> int:
    """
    Compute dynamic broker server UTC offset from live tick timestamp vs system UTC.
    XM MT5 typically runs on Cyprus/Eastern European time:
    - Winter: GMT+2 (7200 sec)
    - Summer: GMT+3 (10800 sec)
    """
    if tick_time_epoch is None:
        try:
            from backend.app.mt5_bridge.mt5_actor import mt5_actor

            def _read_tick_epoch():
                import MetaTrader5 as mt5
                if mt5.terminal_info():
                    for s in ["EURUSD#", "EURUSD", "GOLD#", "GOLD", "OILCash#", "OILCash", "BTCUSD#"]:
                        t = mt5.symbol_info_tick(s)
                        if t and t.time:
                            return t.time
                return None

            tick_time_epoch = mt5_actor.execute_sync(_read_tick_epoch)
        except Exception:
            pass

    if tick_time_epoch is None:
        return settings.BROKER_TZ_OFFSET_SEC

    if system_utc_epoch is None:
        system_utc_epoch = int(now_utc().timestamp())

    raw_diff = tick_time_epoch - system_utc_epoch
    # Snap to nearest 1800-second boundary within [-43200, +43200]
    snapped = round(raw_diff / 1800.0) * 1800
    return int(snapped)


def broker_epoch_to_utc(broker_epoch: int, offset_sec: Optional[int] = None) -> datetime:
    """
    Convert broker local server epoch timestamp to timezone-aware UTC datetime.
    Ensures MT5 deal/position timestamps do not get inflated by broker offset (+2h / +3h).
    """
    sec = offset_sec if offset_sec is not None else compute_broker_offset_sec()
    utc_epoch = broker_epoch - sec
    cur_epoch = int(now_utc().timestamp())
    if utc_epoch > cur_epoch + 60:
        utc_epoch = cur_epoch
    return datetime.fromtimestamp(utc_epoch, tz=timezone.utc)


def get_broker_time(utc_dt: Optional[datetime] = None, offset_sec: Optional[int] = None) -> datetime:
    """Calculate broker server datetime from UTC and offset."""
    dt = utc_dt or now_utc()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    sec = offset_sec if offset_sec is not None else settings.BROKER_TZ_OFFSET_SEC
    return dt + timedelta(seconds=sec)


def get_broker_midnight_utc(reference_utc: Optional[datetime] = None, offset_sec: Optional[int] = None) -> datetime:
    """
    Get the UTC datetime corresponding to today's 00:00:00 broker server time.
    Used to anchor daily baseline equity and daily drawdown calculations.
    """
    dt = reference_utc or now_utc()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    sec = offset_sec if offset_sec is not None else settings.BROKER_TZ_OFFSET_SEC

    # Convert to broker naive local perspective
    broker_dt = dt + timedelta(seconds=sec)
    broker_midnight = broker_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    # Convert back to UTC
    return broker_midnight - timedelta(seconds=sec)


def is_rollover_period(broker_dt: Optional[datetime] = None, offset_sec: Optional[int] = None) -> bool:
    """
    Check if current broker time is in the rollover danger window (23:50 to 01:10).
    During rollover, broker spreads widen drastically, swaps are assessed, and new entries are blocked.
    """
    b_dt = broker_dt or get_broker_time(offset_sec=offset_sec)
    time_minutes = b_dt.hour * 60 + b_dt.minute
    # 23:50 is 1430 minutes; 01:10 is 70 minutes
    return time_minutes >= 1430 or time_minutes < 70


def get_bar_time_offset_sec() -> int:
    """Seconds by which MT5 bar/server epoch labels are AHEAD of true UTC (XM: 7200 winter / 10800 summer).

    MT5 returns bar times as broker SERVER wall-clock epochs, not UTC. This derives the live offset from a
    fresh tick, but only accepts it when it is a whole-hour value within +-1h of the configured
    BROKER_TZ_OFFSET_SEC (a stale weekend tick must never yield a bogus offset); otherwise the configured
    value is used.
    """
    fallback = int(settings.BROKER_TZ_OFFSET_SEC)
    try:
        from backend.app.mt5_bridge.mt5_actor import mt5_actor

        def _read_bar_offset():
            import MetaTrader5 as mt5
            if mt5.terminal_info():
                now_epoch = int(now_utc().timestamp())
                for s in ["EURUSD#", "EURUSD", "GOLD#", "GOLD", "BTCUSD#", "BTCUSD"]:
                    t = mt5.symbol_info_tick(s)
                    if t and t.time:
                        raw = int(t.time) - now_epoch
                        rounded = int(round(raw / 3600.0) * 3600)
                        if abs(raw - rounded) <= 1200 and abs(rounded - fallback) <= 3600:
                            return rounded
                        break
            return None

        live_off = mt5_actor.execute_sync(_read_bar_offset)
        if live_off is not None:
            return live_off
    except Exception:
        pass
    return fallback


def mt5_epochs_to_utc(epochs, offset_sec: Optional[int] = None):
    """Convert MT5 bar epoch labels (broker server time) to a true-UTC pandas datetime Series/Index."""
    import pandas as pd

    off = int(offset_sec) if offset_sec is not None else get_bar_time_offset_sec()
    return pd.to_datetime(epochs - off, unit="s", utc=True)

