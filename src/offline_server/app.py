import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import Settings, settings
from .health import HealthMonitor, watch
from .routes.kitchen import router as kitchen_router
from .routes.orders import router as orders_router
from .routes.status import router as status_router
from .store import BillStore, MemoryBillStore
from .sync import SyncTracker, sync_loop


def create_app(config: Settings, store: BillStore | None = None) -> FastAPI:
    """Build the app. Tests call this with their own settings and store."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Runs once when the server starts (before yield) and once when it
        # stops (after). Both background jobs need Railway's address; sending
        # bills also needs the key.
        tasks: list[asyncio.Task] = []
        client = httpx.AsyncClient()
        if config.main_server:
            tasks.append(
                asyncio.create_task(
                    watch(
                        app.state.monitor,
                        client,
                        config.main_server,
                        config.health_interval_seconds,
                        config.health_timeout_seconds,
                    )
                )
            )
        if app.state.sync_enabled:
            tasks.append(
                asyncio.create_task(
                    sync_loop(
                        app.state.monitor,
                        app.state.store,
                        client,
                        app.state.sync,
                        base_url=config.main_server,
                        key=config.offline_server_key,
                        interval=config.sync_interval_seconds,
                        batch_size=config.sync_batch_size,
                        max_backoff=config.sync_max_backoff_seconds,
                    )
                )
            )
        yield
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await client.aclose()

    app = FastAPI(title="CTC offline server", lifespan=lifespan)
    app.state.monitor = HealthMonitor(switch_after=config.health_switch_after)
    app.state.store = store if store is not None else MemoryBillStore()
    app.state.sync = SyncTracker()
    app.state.sync_enabled = bool(config.main_server and config.offline_server_key)

    # Lets the live POS website call this server from the browser. Private
    # network: Chrome asks a public HTTPS site for this extra permission
    # before it may call localhost or a Wi-Fi address.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origin_list,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["content-type", "authorization"],
        allow_private_network=True,
    )

    app.include_router(status_router)
    app.include_router(orders_router)
    app.include_router(kitchen_router)
    return app


app = create_app(settings)


def startServer():
    """What the offline-server command runs: the counter PC's way to start."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every request, which is one line per health check every few
    # seconds; only its problems are worth keeping. Switches log on their own.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if settings.main_server and not settings.offline_server_key:
        logging.getLogger("offline_server").warning(
            "OFFLINE_SERVER_KEY is not set: bills will be kept here but never sent to Railway"
        )
    uvicorn.run(app, host=settings.host, port=settings.port)
