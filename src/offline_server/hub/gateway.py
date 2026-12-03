"""Every POS call in the cafe comes through here.

  internet up, nothing waiting   handed to live as it is (proxy.py), and the
                                 answer read on the way back: who signed in
                                 with which token, and any order in it, so the
                                 hub's copy is never more than a moment old.
  internet down, or the outage's
  changes still going back       answered by the hub itself (engine.py) for
                                 everything the cafe does in the building.
                                 Anything that needs the outside world (online
                                 payments, the customer app, reports) says so
                                 plainly instead of failing oddly.

A call that went out to live but got no answer is never done again here: it
may already have happened on live, and doing it twice could make a second
order. The POS is told to check first.
"""

import json
import logging
import re
import threading

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from ..health import HealthMonitor
from . import engine
from .proxy import Unreachable, Unsure, bearer, forward
from .store import HubStore

log = logging.getLogger("offline_server.hub.gateway")

NEEDS_INTERNET = (
    "This needs the internet. The cafe is running on the counter PC until it is back: billing, tables "
    "and the kitchen still work."
)
UNSURE = (
    "The internet dropped while this was being saved, so it may or may not have gone through. "
    "Check Live Orders before trying again."
)


def _learn(store: HubStore, request: Request, path: str, status: int, data) -> None:
    """Read live's answer on its way back to the POS."""
    if status >= 400 or not isinstance(data, dict):
        return
    token = bearer(request)
    staff = data.get("staff")
    if path in ("/api/auth/login", "/api/auth/pin-login") and isinstance(staff, dict):
        if isinstance(data.get("token"), str):
            # A PIN switch ends the sign-in it switched from, on live; the
            # hub forgets that one too, so it cannot be used during an outage.
            if path == "/api/auth/pin-login" and token and token != data["token"]:
                store.forget_session(token)
            store.remember_session(data["token"], staff, "live")
        return
    if path == "/api/auth/me" and isinstance(staff, dict) and token:
        store.remember_session(token, staff, "live")
        return
    if path == "/api/auth/logout":
        store.forget_session(token)
        return
    order = data.get("order")
    if isinstance(order, dict):
        store.learn_order(order)
    orders = data.get("orders")
    if isinstance(orders, list) and request.method == "POST":
        for o in orders:
            store.learn_order(o)


class Gateway:
    def __init__(self, *, store: HubStore, monitor: HealthMonitor, client: httpx.AsyncClient, base_url: str, mirror) -> None:
        self.store = store
        self.monitor = monitor
        self.client = client
        self.base_url = base_url
        self.mirror = mirror
        # One change at a time: two tills paying the same order at once must
        # not both read it before either has saved.
        self.lock = threading.Lock()

    ORDER_PATH = re.compile(r"^/api/orders/(9\d{8})(/.*)?$")

    def _live_path(self, path: str) -> str:
        """A hub order the POS still knows by its hub id, after live gave it a
        real one, is asked for under the real one."""
        m = self.ORDER_PATH.match(path)
        if not m:
            return path
        moved = self.store.get_meta(f"moved:{m.group(1)}")
        return f"/api/orders/{moved}{m.group(2) or ''}" if moved else path

    BODY_ID_PATHS = ("/api/orders/pay-split", "/api/orders/service-charge/remove")

    def _live_body(self, path: str, body: bytes) -> bytes:
        """The same for order ids in the body: a screen opened before the
        handback can still send a hub id in order_ids."""
        if path not in self.BODY_ID_PATHS or not body:
            return body
        try:
            data = json.loads(body)
        except ValueError:
            return body
        ids = data.get("order_ids") if isinstance(data, dict) else None
        if not isinstance(ids, list):
            return body
        mapped = []
        changed = False
        for i in ids:
            moved = self.store.get_meta(f"moved:{i}") if isinstance(i, int) and i >= 900_000_000 else None
            mapped.append(int(moved) if moved else i)
            changed = changed or bool(moved)
        return json.dumps({**data, "order_ids": mapped}).encode() if changed else body

    def serving_locally(self) -> bool:
        """True while the hub answers the cafe itself."""
        if not self.base_url:
            return True
        if self.monitor.mode != "online":
            return self.monitor.mode == "offline"
        return self.store.count_orders("waiting") > 0

    async def handle(self, request: Request) -> Response:
        path = request.url.path
        # The same guard live keeps (SERVER/index.js): a write whose page came
        # from somewhere else is refused, so no other site open in a browser
        # in the cafe can act on the POS's behalf.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlsplit

                if urlsplit(origin).netloc != request.headers.get("host", ""):
                    return JSONResponse({"error": "Cross-origin request refused"}, status_code=403)
        body = await request.body()
        if not self.serving_locally():
            try:
                res = await forward(request, self.client, self.base_url, self._live_body(path, body),
                                    path=self._live_path(path))
            except Unreachable as err:
                # Two misses in a row and the watcher would say so anyway; this
                # call is not left waiting for it.
                self.monitor.record(False)
                self.monitor.record(False)
                log.warning("live unreachable on %s %s (%s): serving it here", request.method, path, err)
            except Unsure as err:
                log.warning("no answer from live on %s %s (%s)", request.method, path, err)
                if request.method in ("GET", "HEAD"):
                    self.monitor.record(False)
                else:
                    return JSONResponse({"error": UNSURE, "unsure": True}, status_code=504)
            else:
                try:
                    _learn(self.store, request, path, res.status, res.json())
                except Exception:
                    log.exception("could not read live's answer to %s", path)
                return res.response()
        return self.local(request, path, body)

    def local(self, request: Request, path: str, body: bytes) -> Response:
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            return JSONResponse({"error": "That request was not readable"}, status_code=400)
        route = engine.match(request.method, path)
        if route is None:
            return JSONResponse({"error": NEEDS_INTERNET, "offline": True}, status_code=503)
        fn, params = route
        ctx = engine.Context(
            store=self.store,
            request=request,
            token=bearer(request),
            query=dict(request.query_params),
            body=payload if isinstance(payload, dict) else {},
            params=params,
        )
        try:
            with self.lock:
                status, data = fn(ctx)
        except engine.Refused as err:
            return JSONResponse(err.body(), status_code=err.status)
        except Exception:
            log.exception("hub could not answer %s %s", request.method, path)
            return JSONResponse({"error": "The counter PC could not do that. Try again."}, status_code=500)
        return JSONResponse(data, status_code=status, headers={"x-ctc-hub": "local"})


PATH_PARAM = re.compile(r"\{(\w+)\}")
