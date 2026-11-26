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
from .routes.orders import router as orders_router
from .routes.status import router as status_router
from .store import BillStore, MemoryBillStore


def create_app(config: Settings, store: BillStore | None = None) -> FastAPI:
    """Build the app. Tests call this with their own settings and store."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Runs once when the server starts (before yield) and once when it
        # stops (after). The watcher only runs when Railway's address is set.
        task = None
        client = httpx.AsyncClient()
        if config.main_server:
            task = asyncio.create_task(
                watch(
                    app.state.monitor,
                    client,
                    config.main_server,
                    config.health_interval_seconds,
                    config.health_timeout_seconds,
                )
            )
        yield
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await client.aclose()

    app = FastAPI(title="CTC offline server", lifespan=lifespan)
    app.state.monitor = HealthMonitor(switch_after=config.health_switch_after)
    app.state.store = store if store is not None else MemoryBillStore()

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
    return app


app = create_app(settings)


def startServer():
    """What the offline-server command runs: the counter PC's way to start."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every request, which is one line per health check every few
    # seconds; only its problems are worth keeping. Switches log on their own.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(app, host=settings.host, port=settings.port)
