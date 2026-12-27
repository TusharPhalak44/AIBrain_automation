"""Watchdog & Offline Spooling Service.

1. Windows OS Sleep Inhibition via SetThreadExecutionState.
2. 5-second async heartbeat checking MySQL and MT5 terminal health.
3. Offline JSONL Deal Spooling when MySQL is disconnected.
4. Auto-replay of spooled deals into MySQL upon recovery.
"""

import asyncio
import ctypes
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional
from sqlalchemy import text
from backend.app.core.config import settings
from backend.app.core.clock_sync import now_utc

logger = logging.getLogger(__name__)


def ea_broker_symbol(symbol: str) -> str:
    """Map an internal pair (`GOLD#`) to the live MT5 chart symbol via the order-executor resolver."""
    from backend.app.core.instruments import resolve_mt5_symbol

    raw = str(symbol or "").strip()
    if not raw:
        return ""
    try:
        resolved = str(resolve_mt5_symbol(raw) or raw).strip()
    except Exception:
        resolved = raw
    return resolved or raw


def ea_chartbot_filename(symbol: str) -> str:
    """Filename PairChartBot writes for the broker chart symbol (`chartbot_GOLD.json`)."""
    broker = ea_broker_symbol(symbol) or str(symbol or "")
    clean = broker.replace("#", "_hash").replace("/", "_")
    return f"chartbot_{clean}.json"


def ea_heartbeat_lookup_keys(symbol: str) -> List[str]:
    """Lookup keys covering the internal pair and the broker chart symbol the EA actually writes."""
    from backend.app.core.instruments import get_symbol_spec

    keys: List[str] = []

    def _add(value: Optional[str]) -> None:
        text = str(value or "").strip().upper()
        if text and text not in keys:
            keys.append(text)
        hashed = text.replace("#", "_HASH")
        if hashed and hashed not in keys:
            keys.append(hashed)

    raw = str(symbol or "").strip()
    _add(raw)
    broker = ea_broker_symbol(raw)
    _add(broker)
    _add(broker.rstrip("#"))
    try:
        spec = get_symbol_spec(raw)
        _add(spec.symbol)
        for alias in spec.aliases or []:
            _add(alias)
    except Exception:
        pass
    _add(raw.rstrip("#"))
    return keys

# Windows Execution State Flags
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def inhibit_windows_sleep(enable: bool = True) -> bool:
    """Inhibit or restore Windows sleep mode to prevent desktop sleep during trading."""
    if sys.platform != "win32":
        return False
    try:
        flags = ES_CONTINUOUS
        if enable:
            flags |= ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
        result = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        return result != 0
    except Exception as e:
        logger.warning(f"Failed to set Windows thread execution state: {e}")
        return False


class WatchdogService:
    """Monitors system health, blocks sleep, and handles offline disaster recovery."""

    def __init__(self, spool_file: Optional[Path] = None):
        self.spool_path = spool_file or settings.MYSQL_SPOOL_PATH
        self.db_healthy: bool = True
        self.mt5_healthy: bool = False
        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        self.cached_telegram_token: Optional[str] = None
        self.cached_admin_chat_id: Optional[str] = None
        self.ea_heartbeats: Dict[str, datetime] = {}
        self._terminal_files_dir: Optional[Path] = None
        self._last_ea_db_sync: Optional[datetime] = None
        self.broker_lost_since_utc: Optional[datetime] = None
        self._broker_loss_reported: bool = False

    @property
    def broker_link_ok(self) -> bool:
        """False while the MT5 terminal runs but has no connection to the broker (prices are frozen)."""
        return self.broker_lost_since_utc is None

    def track_broker_link(self, terminal_online: bool, app_connected: bool, now: datetime) -> Optional[str]:
        """Follow the terminal's broker link. Returns 'LOST' once an outage passes 2 minutes and 'RESTORED' after it."""
        if terminal_online:
            reported = self._broker_loss_reported
            if not reported:
                self.broker_lost_since_utc = None
            return "RESTORED" if reported else None
        if self.broker_lost_since_utc is None:
            if not app_connected:
                return None  # the app itself is not connected: already shown as offline
            self.broker_lost_since_utc = now
        if not self._broker_loss_reported and (now - self.broker_lost_since_utc).total_seconds() >= 120:
            self._broker_loss_reported = True
            return "LOST"
        return None

    async def report_broker_link(self, change: str, now: datetime) -> None:
        """Log, store and send one alert for a lost or restored broker link."""
        since = self.broker_lost_since_utc or now
        minutes = int((now - since).total_seconds() // 60)
        lost = change == "LOST"
        if lost:
            title = "MetaTrader lost its broker connection"
            details = "Prices are frozen, so no pair is scanned and no trade can open or be managed. Check the internet connection."
            logger.critical(f"BROKER_LINK_LOST since {since.isoformat()}: {details}")
        else:
            title = "MetaTrader is connected to the broker again"
            details = f"The connection was down for {minutes} minutes."
            logger.warning(f"BROKER_LINK_RESTORED after {minutes} min (lost {since.isoformat()})")
            self._broker_loss_reported = False
            self.broker_lost_since_utc = None
        try:
            from backend.app.db.models import SystemHealthEvent
            from backend.app.db.session import SessionLocal

            with SessionLocal() as session:
                session.add(
                    SystemHealthEvent(
                        component="BROKER_LINK",
                        severity="CRITICAL" if lost else "INFO",
                        title=title,
                        details_json=json.dumps({"lost_since_utc": since.isoformat(), "minutes": minutes}),
                        event_time_utc=now,
                    )
                )
                session.commit()
        except Exception as exc:
            logger.warning(f"Broker link event could not be stored: {exc}")
        try:
            from backend.app.ai_brain.telegram_notifier import telegram_notifier

            await telegram_notifier.notify_system_guardrail(
                "BROKER_LINK", title, details, "No action needed" if not lost else "Waiting for the connection",
                severity="CRITICAL" if lost else "INFO", bypass_dedup=True,
            )
        except Exception as exc:
            logger.warning(f"Broker link alert could not be sent: {exc}")

    def spool_closed_deal(self, deal_data: Dict[str, Any]) -> bool:
        """
        Buffer an emergency closed-deal reconciliation record to JSONL
        when MySQL is unreachable.
        """
        try:
            self.spool_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "spooled_at_utc": now_utc().isoformat(),
                "deal": deal_data,
            }
            with open(self.spool_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
            logger.warning(f"Spooled deal to emergency offline buffer: {deal_data.get('position_id')}")
            return True
        except Exception as e:
            logger.error(f"Failed to spool deal to disk: {e}")
            return False

    def get_spooled_records(self) -> List[Dict[str, Any]]:
        """Read all pending spooled records from disk."""
        if not self.spool_path.exists():
            return []
        records = []
        try:
            with open(self.spool_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        records.append(json.loads(line))
        except Exception as e:
            logger.error(f"Error reading spool file: {e}")
        return records

    def clear_spool(self) -> None:
        """Clear the spool file after successful database replay."""
        try:
            if self.spool_path.exists():
                self.spool_path.unlink()
                logger.info("Emergency offline deal spool cleared.")
        except Exception as e:
            logger.error(f"Error clearing spool file: {e}")

    def replay_spool_into_db(self, session) -> int:
        """
        Replay spooled deal records into the database upon connection restoration.
        Returns the count of successfully processed records.
        """
        from backend.app.db.models import TradeLedger

        records = self.get_spooled_records()
        if not records:
            return 0

        def _spooled_time(raw: Any) -> datetime:
            """Broker close time carried by the spooled deal (never the replay time, unless it is missing)."""
            try:
                dt = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                return now_utc()

        replayed_count = 0
        try:
            for item in records:
                deal = item.get("deal", {})
                closed_at = _spooled_time(deal.get("closed_at_utc") or item.get("spooled_at_utc"))
                pos_id = deal.get("position_id")
                if not pos_id:
                    continue

                # Check if position already exists in TradeLedger
                existing = session.query(TradeLedger).filter_by(position_id=pos_id).first()
                if existing and str(existing.status or "").upper() == "CLOSED":
                    # Already closed by the reconciler with full context (R, hooks): never overwrite it
                    replayed_count += 1
                    continue
                if existing:
                    existing.status = "CLOSED"
                    existing.exit_price = deal.get("exit_price")
                    existing.gross_pnl = deal.get("gross_pnl", 0.0)
                    existing.commission = deal.get("commission", 0.0)
                    existing.swap = deal.get("swap", 0.0)
                    existing.net_pnl = deal.get("net_pnl", 0.0)
                    existing.exit_reason = deal.get("exit_reason", "MANUAL_MOBILE")
                    existing.closed_at_utc = closed_at
                else:
                    new_trade = TradeLedger(
                        account_type=deal.get("account_type", "DEMO"),
                        position_id=pos_id,
                        order_ticket=deal.get("order_ticket"),
                        symbol=deal.get("symbol", "UNKNOWN"),
                        magic_number=deal.get("magic_number", 0),
                        mode=deal.get("mode", "MANUAL"),
                        direction=deal.get("direction", "BUY"),
                        status="CLOSED",
                        lots=deal.get("lots", 0.01),
                        initial_lots=deal.get("initial_lots", 0.01),
                        entry_price=deal.get("entry_price", 0.0),
                        sl=deal.get("sl", 0.0),
                        tp1=deal.get("tp1", 0.0),
                        tp2=deal.get("tp2", 0.0),
                        exit_price=deal.get("exit_price"),
                        gross_pnl=deal.get("gross_pnl", 0.0),
                        commission=deal.get("commission", 0.0),
                        swap=deal.get("swap", 0.0),
                        net_pnl=deal.get("net_pnl", 0.0),
                        exit_reason=deal.get("exit_reason", "MANUAL_MOBILE"),
                        opened_at_utc=_spooled_time(deal.get("opened_at_utc")) if deal.get("opened_at_utc") else closed_at,
                        closed_at_utc=closed_at,
                    )
                    session.add(new_trade)
                replayed_count += 1

            session.commit()
            self.clear_spool()
            logger.info(f"Replayed {replayed_count} spooled deals into MySQL successfully.")
            return replayed_count
        except Exception as e:
            session.rollback()
            logger.error(f"Failed to replay spool into database: {e}")
            return 0

    DB_FAILS_BEFORE_LOST = 2

    def update_db_health(self, ping_ok: bool) -> bool:
        """Healthy until DB_FAILS_BEFORE_LOST pings in a row fail (one slow ping under load is not an outage)."""
        if ping_ok:
            self._db_fail_streak = 0
            return True
        self._db_fail_streak = int(getattr(self, "_db_fail_streak", 0) or 0) + 1
        return self._db_fail_streak < self.DB_FAILS_BEFORE_LOST

    async def check_mysql(self) -> bool:
        """Check MySQL responsiveness with a lightweight SELECT 1 query."""
        from backend.app.db.session import engine

        loop = asyncio.get_running_loop()

        def _ping():
            with engine.connect() as conn:
                res = conn.execute(text("SELECT 1")).scalar()
                return res == 1

        try:
            return await asyncio.wait_for(loop.run_in_executor(None, _ping), timeout=3.0)
        except Exception:
            return False

    def write_python_heartbeat(
        self,
        heartbeat_dir: Optional[Path] = None,
        execution_mode: Optional[str] = None,
        daily_dd_limit_pct: Optional[float] = None,
        heartbeat_timeout_sec: Optional[int] = None,
    ) -> Optional[Path]:
        """Write atomic 5-second Python->EA heartbeat JSON file for MT5 EA dead-man switch."""
        import os

        try:
            target_dir = Path(heartbeat_dir) if heartbeat_dir is not None else self.resolve_mt5_files_dir()
            target_dir.mkdir(parents=True, exist_ok=True)
            mode_val = execution_mode
            dd_val = daily_dd_limit_pct
            timeout_val = heartbeat_timeout_sec
            if mode_val is None or dd_val is None or timeout_val is None:
                try:
                    from backend.app.db.models import AppSettings
                    from backend.app.db.session import SessionLocal
                    with SessionLocal() as db:
                        st = db.query(AppSettings).filter_by(id=1).first()
                        if st:
                            mode_val = mode_val or st.execution_mode
                            dd_val = float(st.daily_dd_limit_pct) if dd_val is None else float(dd_val)
                            timeout_val = int(getattr(st, "ea_heartbeat_timeout_sec", 120) or 120) if timeout_val is None else int(timeout_val)
                except Exception:
                    pass
            dd_f = float(dd_val if dd_val is not None else 2.0)
            timeout_i = int(timeout_val if timeout_val is not None else 120)
            now = now_utc()
            payload = {
                "timestamp_utc": now.isoformat(),
                "epoch_utc": int(now.timestamp()),
                "db_healthy": bool(self.db_healthy),
                "mt5_healthy": bool(self.mt5_healthy),
                "execution_mode": str(mode_val or "MONITOR"),
                "daily_dd_limit_pct": round(dd_f, 2),
                "ea_backstop_dd_pct": round(dd_f + 1.0, 2),
                "heartbeat_timeout_sec": timeout_i,
            }
            hb_path = target_dir / "python_heartbeat.json"
            tmp_path = target_dir / "python_heartbeat.json.tmp"
            tmp_path.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp_path, hb_path)
            return hb_path
        except Exception as e:
            logger.debug(f"Python->EA heartbeat write note: {e}")
            return None

    def resolve_mt5_files_dir(self) -> Path:
        """Folder the EA actually reads/writes (`<terminal data_path>/MQL5/Files`).

        Uses MT5_FILES_DIR when configured; otherwise asks the connected terminal for its data path,
        so the Python heartbeat lands where PairChartBot.mq5 looks for it. Falls back to the local
        data folder only when neither is available.
        """
        configured = (getattr(settings, "MT5_FILES_DIR", "") or "").strip()
        if configured:
            return settings.mt5_files_path
        cached = getattr(self, "_terminal_files_dir", None)
        if cached is not None:
            return cached
        try:
            from backend.app.mt5_bridge.connector import mt5_connector

            if mt5_connector.is_connected:
                from backend.app.mt5_bridge.mt5_actor import mt5_actor

                def _info():
                    import MetaTrader5 as mt5
                    return mt5.terminal_info()

                info = mt5_actor.execute_sync(_info)
                data_path = getattr(info, "data_path", None) if info is not None else None
                if data_path:
                    files_dir = Path(data_path) / "MQL5" / "Files"
                    if files_dir.is_dir():
                        self._terminal_files_dir = files_dir
                        logger.info(f"MT5 EA file bridge folder resolved to {files_dir}")
                        return files_dir
        except Exception as exc:
            logger.debug(f"MT5 Files folder resolve note: {exc}")
        return settings.mt5_files_path

    def _record_ea_heartbeat(self, out: Dict[str, datetime], symbol: str, ts: datetime) -> None:
        for key in ea_heartbeat_lookup_keys(symbol):
            prev = out.get(key)
            if prev is None or ts > prev:
                out[key] = ts

    def read_ea_heartbeats(self, files_dir: Optional[Path] = None) -> Dict[str, datetime]:
        """Read PairChartBot heartbeat files using the same broker symbol map as order execution.

        The EA writes `chartbot_<broker symbol>.json` (`chartbot_GOLD.json` on this account).
        File modification time is used (not the EA's broker-server TimeCurrent) so the age is true UTC.
        """
        out: Dict[str, datetime] = {}
        try:
            folder = Path(files_dir) if files_dir is not None else self.resolve_mt5_files_dir()
            seen = set()
            for f in folder.glob("chartbot_*.json"):
                seen.add(f.name.lower())
                try:
                    payload = json.loads(f.read_text(encoding="utf-8", errors="ignore") or "{}")
                    sym = str(payload.get("symbol") or "").strip()
                    if not sym:
                        sym = f.stem[len("chartbot_"):].replace("_hash", "#")
                    ts = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
                    self._record_ea_heartbeat(out, sym, ts)
                except Exception as exc:
                    logger.debug(f"EA heartbeat file {f.name} unreadable: {exc}")

            # Also open the broker-mapped filename for each known internal pair, in case the
            # glob missed a file whose name uses the live MT5 symbol rather than the `#` key.
            try:
                from backend.app.core.instruments import ALL_SYMBOLS
                for internal in ALL_SYMBOLS:
                    mapped = folder / ea_chartbot_filename(internal)
                    if mapped.name.lower() in seen or not mapped.is_file():
                        continue
                    ts = datetime.fromtimestamp(mapped.stat().st_mtime, tz=timezone.utc)
                    self._record_ea_heartbeat(out, internal, ts)
            except Exception as map_exc:
                logger.debug(f"EA broker-mapped heartbeat read note: {map_exc}")
        except Exception as exc:
            logger.debug(f"EA heartbeat scan note: {exc}")
        self.ea_heartbeats = out
        return out

    def sync_ea_heartbeats_to_db(self, session, heartbeats: Optional[Dict[str, datetime]] = None) -> int:
        """Persist the latest EA heartbeat per trading pair using the broker symbol map.

        Internal `GOLD#` resolves to the live chart symbol (`GOLD`), so `chartbot_GOLD.json`
        protects the `GOLD#` pair.
        """
        from backend.app.db.models import TradingPairBot

        hb = heartbeats if heartbeats is not None else self.ea_heartbeats
        updated = 0
        for pair in session.query(TradingPairBot).all():
            ts = None
            for key in ea_heartbeat_lookup_keys(str(pair.symbol or "")):
                ts = hb.get(key)
                if ts is not None:
                    break
            if ts is None:
                continue
            cur = pair.ea_last_heartbeat_utc
            if cur is not None and cur.tzinfo is None:
                cur = cur.replace(tzinfo=timezone.utc)
            if cur is None or ts > cur:
                pair.ea_last_heartbeat_utc = ts
                updated += 1
        if updated:
            session.commit()
        return updated

    def ea_heartbeat_ok(self, symbol: str, timeout_sec: int = 120, now: Optional[datetime] = None) -> bool:
        hb = getattr(self, "ea_heartbeats", None) or {}
        ts = None
        for key in ea_heartbeat_lookup_keys(symbol):
            ts = hb.get(key)
            if ts is not None:
                break
        if ts is None:
            return False
        ref = now or datetime.now(timezone.utc)
        return (ref - ts).total_seconds() <= max(30, int(timeout_sec or 120))

    async def check_mt5(self) -> bool:
        """Check MT5 terminal connection state strictly via mt5_actor."""
        try:
            from backend.app.mt5_bridge.mt5_actor import mt5_actor

            def _check():
                import MetaTrader5 as mt5
                return mt5.terminal_info()

            term_info = await mt5_actor.run_quote(_check)
            return term_info is not None and getattr(term_info, "connected", False)
        except Exception:
            return False

    async def heartbeat_loop(self) -> None:
        """Continuous 5-second asynchronous watchdog pulse."""
        logger.info("Watchdog heartbeat loop started.")
        inhibit_windows_sleep(True)

        while self._running:
            try:
                # 1. Check MySQL
                prev_db = self.db_healthy
                self.db_healthy = self.update_db_health(await self.check_mysql())

                if not self.db_healthy and prev_db:
                    logger.critical("ALERT: MySQL connection lost! Offline deal spooling engaged.")
                    # In production, dispatch emergency alert via Telegram using cached token

                elif self.db_healthy and not prev_db:
                    logger.info("ALERT RECOVERED: MySQL reconnected! Initiating offline spool replay.")
                    from backend.app.db.session import SessionLocal

                    with SessionLocal() as session:
                        self.replay_spool_into_db(session)

                # 2. Check MT5 (via mt5_actor)
                self.mt5_healthy = await self.check_mt5()
                from backend.app.mt5_bridge.connector import mt5_connector

                _link_now = datetime.now(timezone.utc)
                change = self.track_broker_link(self.mt5_healthy, bool(mt5_connector.is_connected), _link_now)
                if change:
                    # In the background: a slow alert during an outage must not delay the EA heartbeat below
                    self._link_report_task = asyncio.create_task(self.report_broker_link(change, _link_now))

                # 3. Write 5s Python->EA heartbeat file for EA dead-man backstop
                self.write_python_heartbeat()

                # 4. Read EA->Python chart heartbeats (persist at most every 30s)
                self.read_ea_heartbeats()
                _now = datetime.now(timezone.utc)
                _last_sync = getattr(self, "_last_ea_db_sync", None)
                if self.db_healthy and (_last_sync is None or (_now - _last_sync).total_seconds() >= 30):
                    self._last_ea_db_sync = _now
                    from backend.app.db.session import SessionLocal

                    with SessionLocal() as session:
                        self.sync_ea_heartbeats_to_db(session)

            except Exception as e:
                logger.error(f"Error in watchdog heartbeat pulse: {e}")

            await asyncio.sleep(5)

    def start(self) -> None:
        """Start background watchdog loop."""
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self.heartbeat_loop())

    def stop(self) -> None:
        """Stop background watchdog loop."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        inhibit_windows_sleep(False)
        logger.info("Watchdog heartbeat stopped.")


watchdog = WatchdogService()

