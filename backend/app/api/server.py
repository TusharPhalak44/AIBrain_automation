"""FastAPI Application Server Factory and Lifecycle Management."""

import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from backend.app.core.auth import ensure_api_auth_token, require_api_auth
from backend.app.core.config import settings
from backend.app.core.watchdog import watchdog
from backend.app.db.session import init_db
from backend.app.mt5_bridge.mt5_actor import mt5_actor
from backend.app.mt5_bridge.deal_reconciler import deal_reconciler
from backend.app.telegram_reports.telegram_bot import telegram_service
from backend.app.ai_brain.scheduler import scheduler
from backend.app.ai_brain.learning.nightly_job import nightly_learning_scheduler
from backend.app.strategy_factory.research_scheduler import ai_research_scheduler
from backend.app.ai_brain.m1_trigger_watcher import m1_trigger_watcher
from backend.app.ai_brain.position_manager import position_manager
from backend.app.api.routes import (
    health,
    settings as settings_route,
    accounts,
    pairs,
    trades,
    reports,
    telegram,
    strategies,
    ai_brain,
    candles,
    db_admin,
    system as system_route,
    learning as learning_route,
    data_layer as data_layer_route,
    factory as factory_route,
    ai_research as ai_research_route,
)
from backend.app.api import websocket

# Setup logger
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent httpx/httpcore from logging request URLs containing Telegram bot tokens
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("XMTradingPortal")


def create_app(enable_lifespan_tasks: bool = True) -> FastAPI:
    """Create and configure FastAPI instance."""
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Initializing TP Portal - Tushar Phalak...")
        try:
            init_db()
            from backend.app.db.session import SessionLocal
            from backend.app.core.startup_validator import validate_startup_auto_readiness
            with SessionLocal() as val_db:
                val_res = validate_startup_auto_readiness(val_db, enforce_downgrade=True)
                if not val_res["auto_ready"]:
                    logger.warning(f"Startup AUTO-readiness warnings: {val_res['warnings']}")
        except Exception as e:
            logger.error(f"Database initialization error on startup: {e}")

        if enable_lifespan_tasks:
            await mt5_actor.start()

            # Enforce safe DEMO default on server startup & hydrate MT5 BEFORE scheduler/position_manager
            # so risk_governor reads live MT5 equity instead of falling back to SOURCE_DB_PROFILE.
            try:
                from pathlib import Path
                from backend.app.db.session import SessionLocal
                from backend.app.db.models import MT5AccountProfile, AppSettings
                from backend.app.mt5_bridge.connector import mt5_connector
                with SessionLocal() as db_session:
                    st = db_session.query(AppSettings).filter_by(id=1).first()
                    if st and st.active_account_type != "DEMO":
                        logger.info(
                            f"Resetting default startup account from '{st.active_account_type}' to 'DEMO' for safety."
                        )
                        st.active_account_type = "DEMO"
                    # Clear stale is_connected flags from previous process run
                    db_session.query(MT5AccountProfile).update({"is_connected": False})
                    db_session.commit()

                    active_acc = "DEMO"
                    prof = db_session.query(MT5AccountProfile).filter_by(account_type=active_acc).first()
                    if (
                        prof
                        and prof.login_id
                        and prof.password_enc
                        and (prof.server_name or "").strip()
                        and prof.terminal_path
                        and Path(prof.terminal_path).exists()
                    ):
                        logger.info(f"Auto-hydrating MT5 connection for configured '{active_acc}' profile from Settings...")
                        try:
                            await asyncio.wait_for(mt5_connector.connect(active_acc), timeout=8.0)
                        except Exception as conn_err:
                            logger.warning(f"MT5 startup auto-connect did not finish in 8s: {conn_err}")
                    else:
                        logger.info(
                            f"MT5 auto-connect skipped on startup: '{active_acc}' profile credentials are not yet configured in Settings."
                        )
            except Exception as e:
                logger.warning(f"MT5 startup auto-connect skipped: {e}")

            watchdog.start()
            deal_reconciler.start()
            from backend.app.ai_brain.telegram_notifier import telegram_notifier
            deal_reconciler.telegram_notifier = telegram_notifier.notify_trade_closed_from_deal
            telegram_service.start()
            position_manager.start()
            m1_trigger_watcher.start()
            await scheduler.start()
            await nightly_learning_scheduler.start()
            await ai_research_scheduler.start()

            # Startup MT5 unified reconciliation (SUBMITTING write-ahead recovery + open/closed deals via mt5_actor)
            try:
                await deal_reconciler.reconcile_all(days=3)
            except Exception as e:
                logger.warning(f"Startup MT5 reconciliation skipped: {e}")

            logger.info("All background safety bridges and services active.")

        yield

        if enable_lifespan_tasks:
            logger.info("Shutting down background services...")
            await ai_research_scheduler.stop()
            await nightly_learning_scheduler.stop()
            await scheduler.stop()
            m1_trigger_watcher.stop()
            position_manager.stop()
            telegram_service.stop()
            deal_reconciler.stop()
            watchdog.stop()
            await mt5_actor.stop()
            logger.info("Shutdown complete.")

    ensure_api_auth_token()

    app = FastAPI(
        title="TP Portal - Tushar Phalak API",
        description="Institutional automated trading portal for Forex Majors, Gold, Oil, and Crypto.",
        version="2.0.0",
        lifespan=lifespan,
    )

    # Restricted CORS origins (never wildcard with credentials)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    auth_deps = [Depends(require_api_auth)]

    # Register API Routers (/api/health stays open; all other /api/* require Bearer token)
    app.include_router(health.router, prefix="/api")
    app.include_router(settings_route.router, prefix="/api", dependencies=auth_deps)
    app.include_router(accounts.router, prefix="/api", dependencies=auth_deps)
    app.include_router(pairs.router, prefix="/api", dependencies=auth_deps)
    app.include_router(pairs.instruments_router, prefix="/api", dependencies=auth_deps)
    app.include_router(trades.router, prefix="/api", dependencies=auth_deps)
    app.include_router(reports.router, prefix="/api", dependencies=auth_deps)
    app.include_router(telegram.router, prefix="/api", dependencies=auth_deps)
    app.include_router(strategies.router, prefix="/api", dependencies=auth_deps)
    app.include_router(ai_brain.router, prefix="/api", dependencies=auth_deps)
    app.include_router(ai_brain.brain_router, prefix="/api", dependencies=auth_deps)
    app.include_router(candles.router, prefix="/api", dependencies=auth_deps)
    app.include_router(db_admin.router, prefix="/api", dependencies=auth_deps)
    app.include_router(system_route.router, prefix="/api", dependencies=auth_deps)
    app.include_router(learning_route.router, prefix="/api", dependencies=auth_deps)
    app.include_router(data_layer_route.router, prefix="/api", dependencies=auth_deps)
    app.include_router(factory_route.router, prefix="/api", dependencies=auth_deps)
    app.include_router(ai_research_route.router, prefix="/api", dependencies=auth_deps)
    app.include_router(websocket.router)

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "backend.app.api.server:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=settings.DEBUG,
    )
