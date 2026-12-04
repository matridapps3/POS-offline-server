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
# "Try again later" answers in a row before an order is set aside for a person.
MAX_RETRIES = 6


class MirrorFailed(Exception):
    pass


@dataclass
class MirrorTracker:
    last_refresh_at: datetime | None = None
    last_refresh_error: str | None = None
    last_push_at: datetime | None = None
    last_push_error: str | None = None
    pushing: bool = False


def apply_state(store: HubStore, state: dict, asked_at: str | None = None) -> None:
    """Take one copy of live's state. asked_at: when it was asked for, so an
    order learned from a live answer after that is not put back to this copy."""
    store.replace_staff(state.get("staff") or [])
    orders = [o for o in state.get("orders") or [] if isinstance(o, dict) and isinstance(o.get("id"), int)]
    # Orders no longer in live's list (an earlier day's, now closed) are
    # dropped, unless the hub still has a change of its own on them.
    store.mirror_orders(orders, keep_ids=set(), older_than=asked_at)
    for key in ("menu", "kitchen", "tables", "bill", "pricing", "offers", "drawer", "pos_settings", "waiters",
                "hub_invoice_last", "hub_ref_last", "hub_code_last", "menu_schedule", "stock"):
        store.set_meta(f"state:{key}", state.get(key))
    store.set_meta("state:day_key", state.get("day_key"))
    # How far this PC's clock is from live's. A clock that is off stamps the
    # wrong day and year on outage bills, so it is shown on /status and logged.
    try:
        live_now = datetime.fromisoformat(str(state.get("now")).replace("Z", "+00:00"))
        skew = round((datetime.now(UTC) - live_now).total_seconds())
        store.set_meta("state:clock_skew", skew)
        if abs(skew) > 300:
            log.warning("this PC's clock is %s seconds off live's: set the right time in Windows", skew)
    except (TypeError, ValueError):
        pass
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


def entry_for(row: dict, store: HubStore | None = None) -> dict:
    """One waiting order as live takes it (lib/hub-sync.js, applyHubOrder)."""
    import json

    order = json.loads(row["body"])
    out = {"hub_id": row["id"], "origin": row["origin"], "order": order}
    if row["origin"] == "hub":
        out["ref"] = row["ref"]
    else:
        out["live_id"] = row["live_id"] or row["id"]
        out["base"] = row["base"]
        if store is not None:
            fields = store.change_entry_fields(row["id"], order)
            if fields is not None:
                out["changed_fields"] = fields
    return out


async def push_once(store: HubStore, client: httpx.AsyncClient, base_url: str, key: str) -> int:
    """Send one batch of waiting orders. Answers how many live settled (an
    order counts as settled once live has given a final answer on it, or it
    was set aside after too many failed tries)."""
    import json

    rows = store.waiting_orders(PUSH_BATCH)
    if not rows:
        return 0
    entries = []
    for r in rows:
        entry = entry_for(r, store)
        # Remembered before it goes: if the answer is lost and the order
        # changes before the next send, this tells which version live has.
        store.record_attempt(r["id"], entry["order"])
        entries.append(entry)
    try:
        res = await client.post(
            f"{base_url}/api/offline/hub/orders",
            json={"orders": entries},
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
            store.mark_order_sent(row["id"], row["changed_at"], r.get("order"), json.loads(row["body"]))
            for w in r.get("warnings") or []:
                log.warning("Railway note on order %s: %s", row["id"], w)
            settled += 1
        elif r.get("ref_taken"):
            # Live has this reference on another order (a counter reset by a
            # reinstall): the order takes the next free one and goes again.
            prefix = str(row["ref"] or "HUB").split("-")[0] or "HUB"
            new_ref = f"{prefix}-{store.next_ref_seq()}"
            store.renumber_order(row["id"], new_ref)
            log.warning("order %s: %s was taken on live, renumbered %s", row["id"], row["ref"], new_ref)
            settled += 1
        elif r.get("conflict"):
            if isinstance(r.get("order"), dict):
                # Live's current copy, so "send again" can go on top of it.
                store.set_meta(f"conflict_live:{row['id']}", r["order"])
            store.mark_order_problem(row["id"], "conflict", str(r.get("error") or "changed on live meanwhile"))
            log.error("order %s clashed with a change on live", row["id"])
            settled += 1
        elif r.get("retry"):
            tries = store.note_retry(row["id"])
            if tries >= MAX_RETRIES:
                # Set aside for a person rather than tried for ever: one order
                # live cannot store must not keep the whole cafe offline.
                reason = str(r.get("error") or "Live could not store it")
                store.mark_order_problem(row["id"], "rejected", f"{reason} (tried {tries} times)")
                log.error("order %s set aside after %s tries: %s", row["id"], tries, reason)
                settled += 1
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
    """Run until the server stops: push what is waiting, then refresh the copy.

    The copy is refreshed even when some orders could not go back yet, so app
    orders and changes made on live keep reaching the cafe's screens."""
    from .store import now_iso

    failures = 0
    while True:
        if monitor.mode == "online":
            round_failed = False
            try:
                tracker.pushing = store.count_orders("waiting") > 0
                while store.count_orders("waiting") > 0:
                    if await push_once(store, client, base_url, key) == 0:
                        raise MirrorFailed("Railway could not store the orders yet, will try again")
                tracker.pushing = False
                tracker.last_push_error = None
                tracker.last_push_at = datetime.now(UTC)
            except MirrorFailed as err:
                round_failed = True
                tracker.last_push_error = str(err)
                log.warning("hub mirror: %s", err)
            except Exception as err:
                round_failed = True
                tracker.last_push_error = f"unexpected error: {type(err).__name__}: {err}"
                log.exception("hub push round failed unexpectedly")
            try:
                asked_at = now_iso()
                apply_state(store, await fetch_state(client, base_url, key), asked_at)
                tracker.last_refresh_at = datetime.now(UTC)
                tracker.last_refresh_error = None
            except MirrorFailed as err:
                round_failed = True
                tracker.last_refresh_error = str(err)
                log.warning("hub mirror: %s", err)
            except Exception as err:
                round_failed = True
                tracker.last_refresh_error = f"unexpected error: {type(err).__name__}: {err}"
                log.exception("hub mirror round failed unexpectedly")
            failures = failures + 1 if round_failed else 0
        await asyncio.sleep(min(interval * (2**failures), 60) if failures else interval)
