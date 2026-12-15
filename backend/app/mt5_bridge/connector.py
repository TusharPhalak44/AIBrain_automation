"""MT5 Terminal Connector, Pair Specs Synchronizer & Demo/Live Guard."""

from datetime import datetime, timedelta
import logging
from decimal import Decimal
from pathlib import Path
import secrets
from typing import Any, Dict, List, Optional, Tuple
from backend.app.core.config import settings
from backend.app.core.crypto_vault import crypto_vault
from backend.app.core.clock_sync import now_utc
from backend.app.mt5_bridge.mt5_actor import mt5_actor, PriorityLevel

logger = logging.getLogger(__name__)

# Fallback known paths for XM MT5
CANDIDATE_PATHS = [
    r"C:\Program Files\XM Global MT5\terminal64.exe",
    r"C:\Program Files\MetaTrader 5\terminal64.exe",
]


def resolve_terminal_path(profile_path: Optional[str] = None) -> str:
    """Find installed MT5 terminal binary path."""
    if profile_path and Path(profile_path).exists():
        return profile_path
    for p in CANDIDATE_PATHS:
        if Path(p).exists():
            return p
    return settings.XM_MT5_TERMINAL_PATH



def _send_close_with_filling_fallback(mt5_mod: Any, req: Dict[str, Any], symbol: str) -> Any:
    """[FIX] Send a close request with the symbol's supported filling mode, falling back through
    IOC -> FOK -> RETURN. Close requests previously omitted `type_filling`, so on symbols that do not
    support the terminal default the emergency flatten / 1-click close was rejected by the broker."""
    from backend.app.mt5_bridge.order_executor import select_filling_mode

    info = mt5_mod.symbol_info(symbol)
    primary = select_filling_mode(mt5_mod, info)
    req = dict(req)
    req["type_filling"] = primary
    res = mt5_mod.order_send(req)
    if res is not None and res.retcode == mt5_mod.TRADE_RETCODE_DONE:
        return res
    for alt in (mt5_mod.ORDER_FILLING_IOC, mt5_mod.ORDER_FILLING_FOK, mt5_mod.ORDER_FILLING_RETURN):
        if alt == primary:
            continue
        req["type_filling"] = alt
        res = mt5_mod.order_send(req)
        if res is not None and res.retcode == mt5_mod.TRADE_RETCODE_DONE:
            return res
    return res


class MT5Connector:
    """Manages connection, synchronization, and safe Demo/Live switching."""

    def __init__(self):
        self.connected_account_type: Optional[str] = None
        self.is_connected: bool = False

    async def connect(
        self,
        account_type: str = "DEMO",
        login_override: Optional[int] = None,
        password_override: Optional[str] = None,
        server_override: Optional[str] = None,
        terminal_path_override: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Connect and authenticate to MT5 terminal for specified account profile."""
        from backend.app.db.session import SessionLocal
        from backend.app.db.models import MT5AccountProfile
        import MetaTrader5 as mt5

        with SessionLocal() as db:
            profile = db.query(MT5AccountProfile).filter_by(account_type=account_type.upper()).first()
            if not profile:
                return False, f"Account profile '{account_type}' not found in database."

            term_path_candidate = terminal_path_override or profile.terminal_path
            terminal_path = resolve_terminal_path(term_path_candidate)
            login = login_override if login_override is not None else (int(profile.login_id) if profile.login_id else None)
            server = (server_override if server_override is not None else (profile.server_name or "")).strip()
            password = password_override or (crypto_vault.decrypt_secret(profile.password_enc) if profile.password_enc else None)

        # Strictly require credentials configured in Settings (never fall back to hardcoded/ambient terminal login)
        missing_fields = []
        if not login:
            missing_fields.append("Login ID")
        if not server:
            missing_fields.append("Server Name")
        if not password:
            missing_fields.append("Password")
        if missing_fields:
            return (
                False,
                f"MT5 credentials not configured in Settings for {account_type.upper()} profile "
                f"(missing: {', '.join(missing_fields)}). Configure them in Settings -> MT5 Profiles.",
            )

        if not Path(terminal_path).exists():
            return False, f"MT5 terminal executable not found at: {terminal_path}"

        def _do_init():
            kwargs = {
                "path": terminal_path,
                "login": int(login),
                "password": password,
                "server": server,
                "timeout": 60000,
            }

            ok = mt5.initialize(**kwargs)
            if not ok:
                err = mt5.last_error()
                return False, f"MT5 initialize failed for login {login} on '{server}': {err}"

            # Verify terminal authenticated to the exact configured account
            acc_info = mt5.account_info()
            if not acc_info:
                err = mt5.last_error()
                return False, f"MT5 account_info failed: {err}"
            if int(acc_info.login) != int(login):
                mt5.shutdown()
                return (
                    False,
                    f"MT5 account mismatch: Settings requested login {login}, but terminal logged into {acc_info.login}.",
                )

            return True, acc_info

        success, result = await mt5_actor.execute(PriorityLevel.P1_POSITIONS, _do_init)

        if not success:
            logger.error(f"MT5 connect failed for {account_type}: {result}")
            return False, str(result)

        acc_info = result
        self.connected_account_type = account_type.upper()
        self.is_connected = True

        # Update profile stats in MySQL (and clear stale is_connected on the other profile)
        with SessionLocal() as db:
            from backend.app.db.models import AppSettings
            db.query(MT5AccountProfile).filter(
                MT5AccountProfile.account_type != account_type.upper()
            ).update({"is_connected": False})
            profile = db.query(MT5AccountProfile).filter_by(account_type=account_type.upper()).first()
            if profile:
                profile.is_connected = True
                profile.last_balance = Decimal(str(acc_info.balance))
                profile.last_equity = Decimal(str(acc_info.equity))
                profile.leverage = int(acc_info.leverage)
                profile.login_id = int(acc_info.login)
                profile.updated_at_utc = now_utc()
            if account_type.upper() == "DEMO":
                st = db.query(AppSettings).filter_by(id=1).first()
                if st and st.active_account_type != "DEMO":
                    st.active_account_type = "DEMO"
                    st.updated_at_utc = now_utc()
            db.commit()

        # Synchronize XM symbol specs in background
        try:
            await self.sync_xm_pair_specs()
        except Exception as se:
            logger.warning(f"Post-connect symbol sync error: {se}")

        logger.info(f"MT5 successfully connected to {account_type} profile (Login: {acc_info.login}, Balance: ${acc_info.balance:.2f}).")
        return True, f"Connected to {account_type} (Login: {acc_info.login}, Server: {acc_info.server})"

    async def disconnect(self) -> bool:
        """Gracefully disconnect from MT5."""
        import MetaTrader5 as mt5
        from backend.app.db.session import SessionLocal
        from backend.app.db.models import MT5AccountProfile

        def _do_shutdown():
            mt5.shutdown()
            return True

        await mt5_actor.execute(PriorityLevel.P1_POSITIONS, _do_shutdown)

        if self.connected_account_type:
            with SessionLocal() as db:
                profile = db.query(MT5AccountProfile).filter_by(account_type=self.connected_account_type).first()
                if profile:
                    profile.is_connected = False
                    profile.updated_at_utc = now_utc()
                    db.commit()

        self.is_connected = False
        self.connected_account_type = None
        logger.info("MT5 disconnected.")
        return True

    async def get_open_positions(self) -> List[Dict[str, Any]]:
        """Query currently active positions on connected MT5 terminal."""
        import MetaTrader5 as mt5

        def _query():
            positions = mt5.positions_get()
            if positions is None:
                return []
            res = []
            for p in positions:
                res.append({
                    "ticket": p.ticket,
                    "symbol": p.symbol,
                    "type": "BUY" if p.type == mt5.ORDER_TYPE_BUY else "SELL",
                    "magic": p.magic,
                    "volume": p.volume,
                    "price_open": p.price_open,
                    "price_current": float(getattr(p, "price_current", p.price_open)),
                    "sl": p.sl,
                    "tp": p.tp,
                    "profit": p.profit,
                    "swap": p.swap,
                    "comment": str(getattr(p, "comment", "") or ""),
                })
            return res

        return await mt5_actor.execute(PriorityLevel.P1_POSITIONS, _query)

    async def get_pending_orders(self) -> List[Dict[str, Any]]:
        """Query currently active resting limit and stop orders on MT5."""
        import MetaTrader5 as mt5

        def _query_orders():
            orders = mt5.orders_get()
            if orders is None:
                return []
            res = []
            for o in orders:
                otype = "BUY_LIMIT" if o.type == mt5.ORDER_TYPE_BUY_LIMIT else (
                    "SELL_LIMIT" if o.type == mt5.ORDER_TYPE_SELL_LIMIT else (
                        "BUY_STOP" if o.type == mt5.ORDER_TYPE_BUY_STOP else "SELL_STOP"
                    )
                )
                res.append({
                    "ticket": o.ticket,
                    "symbol": o.symbol,
                    "type": otype,
                    "type_desc": otype,
                    "magic": o.magic,
                    "volume": float(o.volume_initial),
                    "price_open": float(o.price_open),
                    "sl": float(o.sl),
                    "tp": float(o.tp),
                    "time_setup": int(o.time_setup),
                    "time_expiration": int(o.time_expiration),
                    "comment": str(o.comment or ""),
                })
            return res

        return await mt5_actor.execute(PriorityLevel.P1_POSITIONS, _query_orders)

    async def emergency_flatten_all(self) -> Tuple[int, List[str]]:
        """Emergency panic close for all open positions across all symbols."""
        import MetaTrader5 as mt5

        def _flatten():
            positions = mt5.positions_get()
            if not positions:
                return 0, []

            closed_count = 0
            errors = []
            for pos in positions:
                tick = mt5.symbol_info_tick(pos.symbol)
                if not tick:
                    errors.append(f"No tick for {pos.symbol}")
                    continue

                close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
                close_price = tick.bid if pos.type == mt5.ORDER_TYPE_BUY else tick.ask

                req = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "position": pos.ticket,
                    "symbol": pos.symbol,
                    "volume": pos.volume,
                    "type": close_type,
                    "price": close_price,
                    "deviation": 20,
                    "magic": pos.magic,
                    "comment": "PANIC_CLOSE",
                }
                res = _send_close_with_filling_fallback(mt5, req, pos.symbol)
                if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                    closed_count += 1
                else:
                    err_msg = res.comment if res else str(mt5.last_error())
                    errors.append(f"Failed to close #{pos.ticket}: {err_msg}")

            # Cancel all resting pending orders (BUY_LIMIT, SELL_LIMIT, etc.)
            pending_orders = mt5.orders_get()
            if pending_orders:
                for o in pending_orders:
                    cancel_req = {
                        "action": mt5.TRADE_ACTION_REMOVE,
                        "order": o.ticket,
                    }
                    c_res = mt5.order_send(cancel_req)
                    if c_res and c_res.retcode == mt5.TRADE_RETCODE_DONE:
                        closed_count += 1
                    else:
                        errors.append(f"Failed to cancel pending #{o.ticket}")

            return closed_count, errors

        return await mt5_actor.execute(PriorityLevel.P0_EMERGENCY, _flatten)

    async def close_single_position(self, ticket: int) -> Tuple[bool, str]:
        """Close a specific open position by ticket."""
        import MetaTrader5 as mt5

        def _close():
            positions = mt5.positions_get(ticket=ticket)
            if not positions:
                return False, f"Position #{ticket} not found on MT5 terminal."

            pos = positions[0]
            tick = mt5.symbol_info_tick(pos.symbol)
            if not tick:
                return False, f"No live quote available for {pos.symbol}"

            close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
            close_price = tick.bid if pos.type == mt5.ORDER_TYPE_BUY else tick.ask

            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": pos.ticket,
                "symbol": pos.symbol,
                "volume": pos.volume,
                "type": close_type,
                "price": close_price,
                "deviation": 20,
                "magic": pos.magic,
                "comment": "Portal 1-Click Close",
            }
            res = _send_close_with_filling_fallback(mt5, req, pos.symbol)
            if not res or res.retcode != mt5.TRADE_RETCODE_DONE:
                err = res.comment if res else str(mt5.last_error())
                return False, f"Close failed: retcode={res.retcode if res else 'None'} ({err})"
            return True, f"Position #{ticket} closed successfully at {close_price}."

        return await mt5_actor.execute(PriorityLevel.P1_POSITIONS, _close)

    async def switch_account_profile(
        self,
        target_account_type: str,
        action_on_positions: str = "KEEP_EA_PROTECTED",
        confirm_token: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Safely transition between DEMO and LIVE profiles.
        Enforces:
        1. Open positions check and user acknowledgment.
        2. Strict CONFIRM_LIVE_TRADING token requirement when transitioning to LIVE.
        """
        target = target_account_type.upper()
        if target not in ("DEMO", "LIVE"):
            return False, {"error": "INVALID_ACCOUNT_TYPE", "message": "Must be DEMO or LIVE"}

        # Strict single-use, time-limited LIVE challenge guard (Phase 0.2)
        if target == "LIVE":
            ok_challenge, err_msg = live_challenge_manager.validate_and_consume(confirm_token)
            if not ok_challenge:
                return False, {
                    "error": "LIVE_CHALLENGE_REQUIRED",
                    "message": err_msg,
                }

        # Check existing positions on currently open terminal
        if self.is_connected:
            open_positions = await self.get_open_positions()
            if open_positions:
                if action_on_positions not in ("KEEP_EA_PROTECTED", "FLATTEN_FIRST"):
                    return False, {
                        "warning": "OPEN_POSITIONS_DETECTED",
                        "open_count": len(open_positions),
                        "positions": open_positions,
                        "message": (
                            f"{len(open_positions)} open positions exist on the terminal. "
                            "You must specify action_on_positions='KEEP_EA_PROTECTED' or 'FLATTEN_FIRST'."
                        ),
                    }

                if action_on_positions == "FLATTEN_FIRST":
                    flattened, errors = await self.emergency_flatten_all()
                    logger.warning(f"Flattened {flattened} positions prior to profile switch. Errors: {errors}")

            # Disconnect previous profile
            await self.disconnect()

        # Connect to new profile
        ok, msg = await self.connect(target)
        if not ok:
            if target == "DEMO":
                from backend.app.db.session import SessionLocal
                from backend.app.db.models import AppSettings
                with SessionLocal() as db:
                    settings_rec = db.query(AppSettings).filter_by(id=1).first()
                    if settings_rec:
                        settings_rec.active_account_type = "DEMO"
                        settings_rec.updated_at_utc = now_utc()
                        db.commit()
                return True, {
                    "status": "SUCCESS",
                    "active_account_type": "DEMO",
                    "mt5_connected": False,
                    "message": f"Switched active account to DEMO (MT5 offline: {msg}).",
                }
            return False, {"error": "CONNECTION_FAILED", "message": msg}

        # Update singleton AppSettings active_account_type
        from backend.app.db.session import SessionLocal
        from backend.app.db.models import AppSettings

        with SessionLocal() as db:
            settings_rec = db.query(AppSettings).filter_by(id=1).first()
            if settings_rec:
                settings_rec.active_account_type = target
                if target == "LIVE":
                    # Real-money safety: never let an AUTO session that was running on DEMO start trading the
                    # LIVE account the instant the connection succeeds. The user must re-arm explicitly.
                    settings_rec.execution_mode = "HALTED"
                settings_rec.updated_at_utc = now_utc()
                db.commit()

        msg = f"Successfully switched to {target} trading profile."
        if target == "LIVE":
            msg += " Execution mode was set to HALTED for safety - re-arm AUTO manually when ready."
        return True, {
            "status": "SUCCESS",
            "active_account_type": target,
            "execution_mode": "HALTED" if target == "LIVE" else None,
            "message": msg,
        }

    async def sync_xm_pair_specs(self) -> Dict[str, Any]:
        """
        Read real live symbol specs from connected XM MT5 terminal
        and sync them to TradingPairBot table in MySQL.
        """
        import MetaTrader5 as mt5
        from backend.app.db.session import SessionLocal
        from backend.app.db.models import TradingPairBot

        def _read_specs():
            with SessionLocal() as db:
                pairs = db.query(TradingPairBot).all()
                results = {}
                for pair in pairs:
                    sym = pair.symbol
                    mt5.symbol_select(sym, True)
                    info = mt5.symbol_info(sym)
                    if not info:
                        # Auto-fallback between Ultra Low (#) and Standard symbol naming
                        alt_sym = sym.rstrip("#") if sym.endswith("#") else f"{sym}#"
                        mt5.symbol_select(alt_sym, True)
                        info = mt5.symbol_info(alt_sym)
                        if info:
                            sym = alt_sym

                    if not info:
                        results[pair.symbol] = {"status": "NOT_FOUND"}
                        continue

                    pair.contract_size = Decimal(str(getattr(info, "trade_contract_size", 100.0)))
                    pair.tick_size = Decimal(str(getattr(info, "trade_tick_size", 0.01)))
                    pair.tick_value = Decimal(str(getattr(info, "trade_tick_value", 1.0)))
                    pair.digits = int(getattr(info, "digits", 2))
                    pair.stops_level = int(getattr(info, "trade_stops_level", getattr(info, "stops_level", 0)))
                    pair.volume_min = Decimal(str(getattr(info, "volume_min", 0.01)))
                    pair.volume_step = Decimal(str(getattr(info, "volume_step", 0.01)))
                    pair.swap_long = Decimal(str(getattr(info, "swap_long", 0.0)))
                    pair.swap_short = Decimal(str(getattr(info, "swap_short", 0.0)))
                    pair.three_day_swap_day = int(getattr(info, "swap_rollover3days", 2))

                    results[pair.symbol] = {
                        "status": "SYNCED",
                        "broker_symbol": sym,
                        "contract_size": float(getattr(info, "trade_contract_size", 100.0)),
                        "tick_size": float(getattr(info, "trade_tick_size", 0.01)),
                        "tick_value": float(getattr(info, "trade_tick_value", 1.0)),
                        "volume_min": float(getattr(info, "volume_min", 0.01)),
                        "volume_step": float(getattr(info, "volume_step", 0.01)),
                        "digits": int(getattr(info, "digits", 2)),
                    }
                db.commit()
                return results

        return await mt5_actor.execute(PriorityLevel.P2_QUOTES_HISTORY, _read_specs)


class LiveChallengeManager:
    """Issues single-use, time-limited (60s) server challenges for switching to LIVE trading."""

    def __init__(self, ttl_seconds: int = 60):
        self._ttl_seconds = ttl_seconds
        self._active_code: Optional[str] = None
        self._expires_at: Optional[datetime] = None

    def issue_challenge(self, ttl_seconds: Optional[int] = None) -> Dict[str, Any]:
        ttl = int(ttl_seconds if ttl_seconds is not None else self._ttl_seconds)
        code = secrets.token_hex(3).upper()
        now = now_utc()
        expires = now + timedelta(seconds=ttl)
        self._active_code = code
        self._expires_at = expires
        return {
            "challenge_code": code,
            "required_input": f"LIVE {code}",
            "expires_in_sec": ttl,
            "expires_at_utc": expires.isoformat(),
        }

    def validate_and_consume(self, confirm_token: Optional[str]) -> Tuple[bool, str]:
        code = self._active_code
        expires = self._expires_at
        # Strictly single-use: always consume/invalidate on validation attempt
        self._active_code = None
        self._expires_at = None

        if not code or not expires:
            return (
                False,
                "No active LIVE confirmation challenge. Call POST /api/accounts/live-challenge first.",
            )
        if now_utc() > expires:
            return (
                False,
                "LIVE confirmation challenge expired (60s limit). Request a new challenge.",
            )
        provided = (confirm_token or "").strip()
        expected = f"LIVE {code}"
        if not secrets.compare_digest(provided, expected):
            return (
                False,
                "Invalid LIVE confirmation challenge code. Type 'LIVE <CODE>' exactly as issued.",
            )
        return True, "OK"

    def clear(self) -> None:
        self._active_code = None
        self._expires_at = None


live_challenge_manager = LiveChallengeManager(ttl_seconds=60)
mt5_connector = MT5Connector()

