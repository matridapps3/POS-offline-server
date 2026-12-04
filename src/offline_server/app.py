import asyncio
import contextlib
import hmac
import logging
import re
import sys
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from .catalog import CatalogTracker, catalog_loop
from .config import HOME, Settings, settings
from .db import SqliteBillStore, open_db
from .health import HealthMonitor, watch
from .housekeeping import cleanup_loop
from .hub.gateway import Gateway
from .hub.mirror import MirrorTracker, mirror_loop
from .hub.proxy import new_client
from .hub.store import HubStore
from .routes.catalog import router as catalog_router
from .routes.kitchen import router as kitchen_router
from .routes.kitchen_page import router as kitchen_page_router
from .routes.orders import router as orders_router
from .routes.status import router as status_router
from .secrets_store import apply_stored_secrets, secret_command
from .store import BillStore
from .sync import SyncTracker, sync_loop

log = logging.getLogger("offline_server")

# Calls from this PC itself are always let in. "testclient" is what FastAPI's
# test client calls itself.
LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}
# The names this PC may be called by in a call from this PC. A web page that
# points its own domain at 127.0.0.1 (DNS rebinding) arrives from this PC but
# under its own name, and is turned away.
LOCAL_NAMES = {"127.0.0.1", "localhost", "[::1]", "testserver"}
# The kitchen pages themselves hold no data, so a tablet can load them: /kitchen
# only sends it on to the POS (whose /api calls need a staff sign-in), and the
# older bills page asks for the password before it fetches anything.
OPEN_TO_LAN = {"/kitchen", "/kitchen/bills"}
PASSWORD_HEADER = "x-offline-password"


def create_app(config: Settings, store: BillStore | None = None, hub_store: HubStore | None = None) -> FastAPI:
    """Build the app. Tests call this with their own settings and store."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Runs once when the server starts (before yield) and once when it
        # stops (after). Both background jobs need Railway's address; sending
        # bills also needs the key.
        # No store handed in means the real server: open the encrypted
        # database now, at start, and close it again at shutdown. Opened here
        # rather than when the file is imported, so importing the app (as the
        # tests do) never touches the counter's database.
        conn = None
        if app.state.store is None:
            conn = open_db(config.db_file, config.db_key)
            app.state.store = SqliteBillStore(conn)
            log.info("database opened at %s", config.db_file)
        tasks: list[asyncio.Task] = []
        client = new_client()
        # The cafe hub shares the bill store's database and lock.
        if app.state.hub_store is None and hasattr(app.state.store, "conn"):
            app.state.hub_store = HubStore(app.state.store.conn, app.state.store.lock)
        if app.state.hub_store is not None:
            app.state.gateway = Gateway(
                store=app.state.hub_store,
                monitor=app.state.monitor,
                client=client,
                base_url=config.main_server,
                mirror=app.state.mirror,
            )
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
        # The menu copy needs Railway's address and the key, like sending does.
        if app.state.sync_enabled:
            tasks.append(
                asyncio.create_task(
                    catalog_loop(
                        app.state.monitor,
                        app.state.store,
                        client,
                        app.state.catalog,
                        base_url=config.main_server,
                        key=config.offline_server_key,
                        interval=config.catalog_interval_seconds,
                    )
                )
            )
        tasks.append(asyncio.create_task(cleanup_loop(app.state.store, config.cleanup_after_days)))
        if app.state.sync_enabled and app.state.hub_store is not None:
            tasks.append(
                asyncio.create_task(
                    mirror_loop(
                        app.state.monitor,
                        app.state.hub_store,
                        client,
                        app.state.mirror,
                        base_url=config.main_server,
                        key=config.offline_server_key,
                        interval=config.hub_refresh_seconds,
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
        if conn is not None:
            conn.close()

    app = FastAPI(title="CTC offline server", lifespan=lifespan)
    app.state.monitor = HealthMonitor(switch_after=config.health_switch_after)
    # Tests hand in a MemoryBillStore; the real server opens the database in
    # lifespan above.
    app.state.store = store
    app.state.hub_store = hub_store
    app.state.gateway = None
    app.state.mirror = MirrorTracker()
    app.state.sync = SyncTracker()
    app.state.catalog = CatalogTracker()
    app.state.config = config
    app.state.sync_enabled = bool(config.main_server and config.offline_server_key)

    # Lets the live POS website call this server from the browser. Private
    # network: Chrome asks a public HTTPS site for this extra permission
    # before it may call localhost or a Wi-Fi address.
    # Another device on the cafe Wi-Fi (the kitchen tablet) must show the LAN
    # password; with none set, only this PC is answered at all. Without this,
    # anyone on the Wi-Fi could read the day's bills or add one.
    @app.middleware("http")
    async def lan_guard(request: Request, call_next):
        host = request.client.host if request.client else ""
        if host in LOOPBACK:
            name = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
            if host != "testclient" and name not in LOCAL_NAMES:
                return JSONResponse({"detail": "Use http://127.0.0.1 to reach this server"}, status_code=403)
            return await call_next(request)
        # GET /status: what every till and the kitchen poll to show the strip
        # and the badge (counts only, nothing personal). /status/orders/...:
        # the owner's buttons for a stuck order, checked against a manager's
        # sign-in like every /api call.
        if (
            request.method == "OPTIONS"
            or request.url.path in OPEN_TO_LAN
            or _pos_path(request.url.path)
            or (request.method == "GET" and request.url.path == "/status")
            or request.url.path.startswith("/status/orders/")
        ):
            return await call_next(request)
        if not config.lan_password:
            return JSONResponse(
                {"detail": "This server only answers its own PC. Set LAN_PASSWORD to let other devices in."},
                status_code=403,
            )
        shown = request.headers.get(PASSWORD_HEADER, "")
        if not hmac.compare_digest(shown.encode(), config.lan_password.encode()):
            return JSONResponse({"detail": "Wrong or missing password"}, status_code=401)
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origin_list,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["content-type", "authorization", PASSWORD_HEADER],
        allow_private_network=True,
    )

    # The cafe hub: every POS call (/api/...) and the POS pages themselves.
    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    async def hub_api(request: Request, rest: str):
        gateway = request.app.state.gateway
        if gateway is None:
            return JSONResponse({"error": "The cafe hub is still starting. Try again in a moment."}, status_code=503)
        return await gateway.handle(request)

    pos_dir = config.pos_dir_path

    @app.get("/", include_in_schema=False)
    def pos_page():
        page = pos_dir / "index.html" if pos_dir else None
        if not page or not page.is_file():
            return JSONResponse(
                {"error": "The POS is not installed on this counter PC. Reinstall the offline server."},
                status_code=404,
            )
        return FileResponse(page, headers={"Cache-Control": "no-cache"})

    @app.get("/{name}.{ext}", include_in_schema=False)
    def pos_root_file(name: str, ext: str):
        return _pos_file(pos_dir, f"{name}.{ext}")

    @app.get("/assets/{rest:path}", include_in_schema=False)
    def pos_asset(rest: str):
        return _pos_file(pos_dir, f"assets/{rest}", cache=True)

    app.include_router(status_router)
    app.include_router(orders_router)
    app.include_router(kitchen_router)
    app.include_router(kitchen_page_router)
    app.include_router(catalog_router)
    return app


# The POS screens and the files they load, open to every device on the cafe
# Wi-Fi: the screens hold nothing until a staff member signs in, and every
# /api call they make is checked against that sign-in.
POS_ROOT_FILES = re.compile(r"^/(index\.html|sw\.js|manifest\.webmanifest|favicon\.(ico|svg|png)|[\w.-]+\.(png|svg|ico|webmanifest))$")


def _pos_path(path: str) -> bool:
    return path == "/" or path.startswith(("/assets/", "/api/")) or bool(POS_ROOT_FILES.match(path))


def _pos_file(pos_dir, rel: str, cache: bool = False):
    if not pos_dir:
        return JSONResponse({"error": "Not found"}, status_code=404)
    target = (pos_dir / rel).resolve()
    # Never a file outside the POS folder, whatever the path says.
    if pos_dir.resolve() not in target.parents or not target.is_file():
        return JSONResponse({"error": "Not found"}, status_code=404)
    headers = {"Cache-Control": "public, max-age=31536000, immutable" if cache else "no-cache"}
    return FileResponse(target, headers=headers)


app = create_app(settings)



class _QuietPolls(logging.Filter):
    """Drops access-log lines for routine successful polls."""

    POLLS = ("/status", "/api/orders/active", "/api/orders/today", "/api/orders/awaiting-payment",
             "/api/tables", "/api/settings/pos", "/api/menu", "/api/printers/status", "/api/games/requests",
             "/api/inventory/low-stock", "/api/orders/recent-done", "/kitchen/orders")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        if len(args) >= 5:
            path, status = str(args[2]).split("?", 1)[0], args[4]
            try:
                ok = int(status) < 400
            except (TypeError, ValueError):
                ok = False
            if ok and path in self.POLLS:
                return False
        return True

def startServer():
    """What the offline-server command runs: the counter PC's way to start.

    `offline-server secret ...` manages the stored secrets instead (see
    secrets_store.py); anything else starts the server.
    """
    if len(sys.argv) > 1 and sys.argv[1] == "secret":
        sys.exit(secret_command(sys.argv[2:]))
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if getattr(sys, "frozen", False):
        # Installed, the program runs with no window, so it writes a log file
        # beside itself instead, a fresh one each week.
        from logging.handlers import TimedRotatingFileHandler

        (HOME / "logs").mkdir(exist_ok=True)
        handlers = [TimedRotatingFileHandler(HOME / "logs" / "offline-server.log", when="W0", backupCount=8)]
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers
    )
    stored = apply_stored_secrets(settings)
    if stored:
        logging.getLogger("offline_server").info(
            "secrets from Windows Credential Manager: %s", ", ".join(stored)
        )
    # httpx logs every request, which is one line per health check every few
    # seconds; only its problems are worth keeping. Switches log on their own.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Every till and the kitchen ask for /status and the order lists every few
    # seconds; a line for each filled the weekly log with nothing. Only
    # answers that went wrong (4xx, 5xx) are kept for those.
    logging.getLogger("uvicorn.access").addFilter(_QuietPolls())
    if settings.main_server and not settings.offline_server_key:
        logging.getLogger("offline_server").warning(
            "OFFLINE_SERVER_KEY is not set: bills will be kept here but never sent to Railway"
        )
    # The Railway key may have just come from Credential Manager, after the
    # app was built, so whether sending is on is decided again here.
    app.state.sync_enabled = bool(settings.main_server and settings.offline_server_key)
    # Installed with no window there is no console to print to, so uvicorn
    # logs through the file set up above.
    log_config = None if getattr(sys, "frozen", False) else uvicorn.config.LOGGING_CONFIG
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=log_config)
