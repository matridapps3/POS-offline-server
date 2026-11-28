"""A copy of the live catalogue: the menu, the tables and the bill settings.

Fetched from Railway (GET /api/offline/catalog, with the offline server key)
every few minutes while the internet is up, and kept in the local database,
so during an outage the counter and the kitchen still have the dishes, prices
and tables exactly as the live POS last had them.

The copy only ever flows one way, from Railway to here, and is replaced whole
each time, so it can never disagree with live for longer than one interval and
can never be written back by mistake.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from .health import HealthMonitor
from .schemas import OfflineBill
from .store import BillStore
from .sync import KEY_HEADER

log = logging.getLogger("offline_server.catalog")

PARTS = ("menu", "tables", "bill")
FETCH_TIMEOUT_SECONDS = 20


class CatalogFailed(Exception):
    """The catalogue could not be fetched this time. The old copy stays."""


@dataclass
class CatalogTracker:
    last_success_at: datetime | None = None
    last_error: str | None = None


async def fetch_catalog(client: httpx.AsyncClient, base_url: str, key: str) -> dict:
    """GET the catalogue from Railway, or raise CatalogFailed."""
    try:
        res = await client.get(
            f"{base_url}/api/offline/catalog", headers={KEY_HEADER: key}, timeout=FETCH_TIMEOUT_SECONDS
        )
    except httpx.HTTPError as err:
        raise CatalogFailed(f"could not reach Railway: {type(err).__name__}") from err
    if res.status_code in (401, 403):
        raise CatalogFailed("Railway refused the offline server key. Check OFFLINE_SERVER_KEY on both sides.")
    if res.status_code != 200:
        raise CatalogFailed(f"Railway answered HTTP {res.status_code}")
    try:
        body = res.json()
    except ValueError as err:
        raise CatalogFailed("Railway's answer was not the catalogue") from err
    if not isinstance(body, dict) or not all(isinstance(body.get(p), (dict, list)) for p in PARTS):
        raise CatalogFailed("Railway's answer was missing part of the catalogue")
    return body


def save(store: BillStore, body: dict, when: datetime) -> None:
    """Keep each part exactly as Railway sent it."""
    for part in PARTS:
        store.save_catalog(part, body[part] if isinstance(body[part], dict) else {"list": body[part]}, when)


def load(store: BillStore) -> dict | None:
    """The saved copy as {menu, tables, bill, fetched_at}, or None if never fetched."""
    saved = {part: store.load_catalog(part) for part in PARTS}
    if any(v is None for v in saved.values()):
        return None
    menu, fetched_at = saved["menu"]
    return {
        "menu": menu,
        "tables": saved["tables"][0].get("list", []),
        "bill": saved["bill"][0],
        "fetched_at": fetched_at,
    }


def price_drift(menu: dict, bill: OfflineBill) -> list[str]:
    """Lines billed at a price the menu copy disagrees with, in the same words
    Railway uses at sync (menuDrift in offline-sync.js), so the counter hears
    about a wrong price at the moment of sale rather than only after the outage.
    Only a warning: the bill is still kept, as Railway also keeps it."""
    variants = menu.get("variants", {}) or {}
    combos = menu.get("combos", {}) or {}
    out = []
    for line in bill.lines:
        if line.variant_id is not None:
            v = variants.get(str(line.variant_id))
            if v is None:
                out.append(f"{line.name}: not on the menu any more")
                continue
            expected = int(v.get("price_paise", 0)) + sum(int(a.price_paise or 0) for a in line.addons)
        else:
            c = combos.get(str(line.combo_id))
            if c is None:
                out.append(f"{line.name}: not on the menu any more")
                continue
            expected = int(c.get("price_paise", 0))
        if expected != line.unit_price_paise:
            out.append(
                f"{line.name}: billed at {line.unit_price_paise / 100:.2f}, the menu now says {expected / 100:.2f}"
            )
    return out


async def catalog_loop(
    monitor: HealthMonitor,
    store: BillStore,
    client: httpx.AsyncClient,
    tracker: CatalogTracker,
    *,
    base_url: str,
    key: str,
    interval: float,
) -> None:
    """Run until the server stops. Fetches only while the watcher says online:
    offline there is nothing to fetch, and the last copy is what is wanted."""
    while True:
        if monitor.mode == "online":
            try:
                body = await fetch_catalog(client, base_url, key)
            except CatalogFailed as err:
                tracker.last_error = str(err)
                log.warning("catalogue not refreshed: %s", err)
            else:
                try:
                    now = datetime.now(UTC)
                    save(store, body, now)
                    tracker.last_success_at = now
                    tracker.last_error = None
                except Exception as err:
                    # A failed save keeps the old copy and the loop alive.
                    tracker.last_error = f"unexpected error: {type(err).__name__}: {err}"
                    log.exception("catalogue could not be saved")
            await asyncio.sleep(interval)
        else:
            # Check back soon, so the first copy arrives right after going online.
            await asyncio.sleep(min(interval, 5))
