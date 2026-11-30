"""Keeping the hub's copy of live fresh, and handing its changes back.

Two jobs, both only while the internet is up:

  refresh  every few seconds, GET /api/offline/hub/state: staff, today's and
           every open order, the menu, where each dish is made, tables,
           prices, offers and the cash drawer. Orders the hub changed and has
           not handed back yet are left as the hub has them.

  push     every order the hub made or changed during an outage goes back
           (POST /api/offline/hub/orders), oldest change first. Live stores
           each one as billed and answers with its own copy, which replaces
           the hub's. A clash (live changed the same order meanwhile) or a
           refusal is kept for the owner and never retried by itself.

While anything is still waiting to go back, the hub keeps serving the cafe
itself even though the internet is up (see Hub.serving_locally), so no
screen ever sees live without the outage's orders on it.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from ..health import HealthMonitor
from ..sync import KEY_HEADER
from .store import HubStore

log = logging.getLogger("offline_server.hub.mirror")

STATE_TIMEOUT = 20
PUSH_TIMEOUT = 30
PUSH_BATCH = 25


class MirrorFailed(Exception):
    pass


@dataclass
class MirrorTracker:
    last_refresh_at: datetime | None = None
    last_refresh_error: str | None = None
    last_push_at: datetime | None = None
    last_push_error: str | None = None
    pushing: bool = False


def apply_state(store: HubStore, state: dict) -> None:
    """Take one copy of live's state."""
    store.replace_staff(state.get("staff") or [])
    orders = [o for o in state.get("orders") or [] if isinstance(o, dict) and isinstance(o.get("id"), int)]
    # Orders no longer in live's list (an earlier day's, now closed) are
    # dropped, unless the hub still has a change of its own on them.
    store.mirror_orders(orders, keep_ids=set())
    for key in ("menu", "kitchen", "tables", "bill", "pricing", "offers", "drawer", "pos_settings", "waiters",
                "hub_invoice_last"):
        store.set_meta(f"state:{key}", state.get(key))
    store.set_meta("state:day_key", state.get("day_key"))
    store.set_meta("state:fetched_at", datetime.now(UTC).isoformat())


async def fetch_state(client: httpx.AsyncClient, base_url: str, key: str) -> dict:
    try:
        res = await client.get(f"{base_url}/api/offline/hub/state", headers={KEY_HEADER: key}, timeout=STATE_TIMEOUT)
    except httpx.HTTPError as err:
        raise MirrorFailed(f"could not reach Railway: {type(err).__name__}") from err
    if res.status_code in (401, 403):
        raise MirrorFailed("Railway refused the offline server key. Check OFFLINE_SERVER_KEY on both sides.")
    if res.status_code == 404:
        raise MirrorFailed("Railway does not have the cafe hub yet: deploy the server, and set OFFLINE_SERVER_KEY there")
    if res.status_code != 200:
        raise MirrorFailed(f"Railway answered HTTP {res.status_code}")
    try:
        body = res.json()
    except ValueError as err:
        raise MirrorFailed("Railway's answer was not the hub state") from err
    if not isinstance(body, dict) or not isinstance(body.get("orders"), list) or not isinstance(body.get("staff"), list):
        raise MirrorFailed("Railway's answer was missing part of the hub state")
    return body


def entry_for(row: dict) -> dict:
    """One waiting order as live takes it (lib/hub-sync.js, applyHubOrder)."""
    import json

    order = json.loads(row["body"])
    out = {"hub_id": row["id"], "origin": row["origin"], "order": order}
    if row["origin"] == "hub":
        out["ref"] = row["ref"]
    else:
        out["live_id"] = row["live_id"] or row["id"]
        out["base"] = row["base"]
    return out


async def push_once(store: HubStore, client: httpx.AsyncClient, base_url: str, key: str) -> int:
    """Send one batch of waiting orders. Answers how many live settled."""
    rows = store.waiting_orders(PUSH_BATCH)
    if not rows:
        return 0
    try:
        res = await client.post(
            f"{base_url}/api/offline/hub/orders",
            json={"orders": [entry_for(r) for r in rows]},
            headers={KEY_HEADER: key},
            timeout=PUSH_TIMEOUT,
        )
    except httpx.HTTPError as err:
        raise MirrorFailed(f"could not reach Railway: {type(err).__name__}") from err
    if res.status_code != 200:
        raise MirrorFailed(f"Railway answered HTTP {res.status_code}")
    results = res.json().get("results")
    if not isinstance(results, list):
        raise MirrorFailed("Railway's answer had no results")
    by_id = {r.get("hub_id"): r for r in results if isinstance(r, dict)}
    settled = 0
    for row in rows:
        r = by_id.get(row["id"])
        if r is None:
            continue
        if r.get("ok"):
            store.mark_order_sent(row["id"], row["changed_at"], r.get("order"))
            for w in r.get("warnings") or []:
                log.warning("Railway note on order %s: %s", row["id"], w)
            settled += 1
        elif r.get("conflict"):
            store.mark_order_problem(row["id"], "conflict", str(r.get("error") or "changed on live meanwhile"))
            log.error("order %s clashed with a change on live", row["id"])
            settled += 1
        elif r.get("retry"):
            continue
        else:
            store.mark_order_problem(row["id"], "rejected", str(r.get("error") or "refused without a reason"))
            log.error("Railway refused order %s: %s", row["id"], r.get("error"))
            settled += 1
    return settled


async def mirror_loop(
    monitor: HealthMonitor,
    store: HubStore,
    client: httpx.AsyncClient,
    tracker: MirrorTracker,
    *,
    base_url: str,
    key: str,
    interval: float,
) -> None:
    """Run until the server stops: push what is waiting, then refresh the copy."""
    failures = 0
    while True:
        if monitor.mode == "online":
            try:
                tracker.pushing = store.count_orders("waiting") > 0
                while store.count_orders("waiting") > 0:
                    if await push_once(store, client, base_url, key) == 0:
                        raise MirrorFailed("Railway could not store the orders yet, will try again")
                tracker.pushing = False
                tracker.last_push_error = None
                tracker.last_push_at = datetime.now(UTC)
                apply_state(store, await fetch_state(client, base_url, key))
                tracker.last_refresh_at = datetime.now(UTC)
                tracker.last_refresh_error = None
                failures = 0
            except MirrorFailed as err:
                failures += 1
                if tracker.pushing:
                    tracker.last_push_error = str(err)
                else:
                    tracker.last_refresh_error = str(err)
                log.warning("hub mirror: %s", err)
            except Exception as err:
                failures += 1
                tracker.last_refresh_error = f"unexpected error: {type(err).__name__}: {err}"
                log.exception("hub mirror round failed unexpectedly")
        await asyncio.sleep(min(interval * (2**failures), 60) if failures else interval)
