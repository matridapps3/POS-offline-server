"""Sending outage bills to Railway once the internet is back.

The rules, in the order they matter:
  - a bill is marked sent only when Railway's answer says it has it. No
    answer, a timeout or a server error leaves it waiting for the next try,
    so a bill is never lost between the two;
  - sending a bill twice is harmless. Railway keys every offline bill by its
    ref and answers "replay" for one it already holds, which also counts as
    sent here;
  - a bill Railway refuses for good (its sums or its fields are wrong) is
    marked rejected with Railway's reason and kept for the owner. It is not
    retried, since sending it again would only be refused again;
  - oldest first, in batches, and after a failed send the gap before the next
    try doubles, up to a ceiling, so a struggling Railway is not hammered.

Railway's route is POST /api/offline/sync, the same one the POS's own Sync
button uses, entered with this server's secret key instead of a staff login.
"""

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from .health import HealthMonitor
from .schemas import OfflineBill
from .store import BillStore

log = logging.getLogger("offline_server.sync")

KEY_HEADER = "X-Offline-Server-Key"
# One batch can be up to 200 bills, each stored with its stock and payment,
# so Railway is given longer than a health check.
SEND_TIMEOUT_SECONDS = 30


class SyncFailed(Exception):
    """The send as a whole did not land. Every bill in it stays waiting."""


@dataclass
class SyncTracker:
    """What /status shows about sending."""

    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    failures_in_a_row: int = 0


@dataclass
class RoundReport:
    sent: int = 0
    replayed: int = 0
    rejected: int = 0
    retry_later: int = 0


def device_of(bill: OfflineBill) -> str:
    """The till's id: what the POS sent, or the part of the ref before the dash."""
    return (bill.device or "").strip() or bill.ref.split("-")[0]


async def send_batch(
    client: httpx.AsyncClient, base_url: str, key: str, device: str, bills: list[OfflineBill]
) -> list[dict]:
    """POST one batch. Answers Railway's per-bill results, or raises SyncFailed."""
    body = {"device": device, "bills": [b.model_dump(mode="json", exclude_none=True) for b in bills]}
    try:
        res = await client.post(
            f"{base_url}/api/offline/sync",
            json=body,
            headers={KEY_HEADER: key},
            timeout=SEND_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as err:
        raise SyncFailed(f"could not reach Railway: {type(err).__name__}") from err
    if res.status_code in (401, 403):
        raise SyncFailed("Railway refused the offline server key. Check OFFLINE_SERVER_KEY on both sides.")
    if res.status_code != 200:
        raise SyncFailed(f"Railway answered HTTP {res.status_code}")
    try:
        results = res.json().get("results")
    except ValueError as err:
        raise SyncFailed("Railway's answer was not the sync reply") from err
    if not isinstance(results, list):
        raise SyncFailed("Railway's answer had no results")
    return results


async def sync_once(
    store: BillStore, client: httpx.AsyncClient, base_url: str, key: str, batch_size: int
) -> RoundReport:
    """Send up to one batch of the oldest waiting bills and record each answer."""
    report = RoundReport()
    bills = store.waiting(batch_size)
    by_device: dict[str, list[OfflineBill]] = defaultdict(list)
    for bill in bills:
        by_device[device_of(bill)].append(bill)

    for device, group in by_device.items():
        results = await send_batch(client, base_url, key, device, group)
        answered = {str(r.get("ref")): r for r in results if isinstance(r, dict)}
        for bill in group:
            r = answered.get(bill.ref)
            if r is None:
                # Railway did not mention it: not proof of anything, try again.
                report.retry_later += 1
            elif r.get("ok") is True and isinstance(r.get("order_id"), int):
                store.mark_sent(bill.ref, r["order_id"])
                if r.get("replay"):
                    report.replayed += 1
                else:
                    report.sent += 1
                for warning in r.get("warnings") or []:
                    log.warning("Railway note on %s: %s", bill.ref, warning)
            elif r.get("retry"):
                # Railway hit a problem of its own, not one with the bill.
                report.retry_later += 1
            else:
                reason = str(r.get("error") or "refused without a reason")
                store.mark_rejected(bill.ref, reason)
                report.rejected += 1
                log.error("Railway refused %s: %s", bill.ref, reason)
    return report


def next_delay(failures_in_a_row: int, interval: float, ceiling: float) -> float:
    """The wait before the next try: the interval, doubled per failure, capped."""
    if failures_in_a_row <= 0:
        return interval
    return min(interval * (2**failures_in_a_row), ceiling)


async def drain(
    store: BillStore, client: httpx.AsyncClient, base_url: str, key: str, batch_size: int
) -> RoundReport:
    """Send batch after batch until nothing is waiting or a round gets nowhere."""
    total = RoundReport()
    while store.count("waiting") > 0:
        r = await sync_once(store, client, base_url, key, batch_size)
        total.sent += r.sent
        total.replayed += r.replayed
        total.rejected += r.rejected
        total.retry_later += r.retry_later
        if r.sent + r.replayed + r.rejected == 0:
            # Everything in the round came back as "try later": stop here and
            # let the backoff decide when, rather than spinning on it.
            raise SyncFailed("Railway could not store the bills yet, will try again")
    return total


async def sync_loop(
    monitor: HealthMonitor,
    store: BillStore,
    client: httpx.AsyncClient,
    tracker: SyncTracker,
    *,
    base_url: str,
    key: str,
    interval: float,
    batch_size: int,
    max_backoff: float,
) -> None:
    """Run until the server stops. Sends only while the watcher says online."""
    while True:
        if monitor.mode == "online" and store.count("waiting") > 0:
            tracker.last_attempt_at = datetime.now(UTC)
            try:
                report = await drain(store, client, base_url, key, batch_size)
            except SyncFailed as err:
                tracker.failures_in_a_row += 1
                tracker.last_error = str(err)
                log.warning("sync failed (%d in a row): %s", tracker.failures_in_a_row, err)
            except Exception as err:
                # Anything unexpected (a full disk, a stored bill that will not
                # rebuild) is a failed round, not the end of sending: the loop
                # stays alive, says so on /status, and tries again later.
                tracker.failures_in_a_row += 1
                tracker.last_error = f"unexpected error: {type(err).__name__}: {err}"
                log.exception("sync round failed unexpectedly")
            else:
                tracker.failures_in_a_row = 0
                tracker.last_error = None
                tracker.last_success_at = datetime.now(UTC)
                log.info(
                    "synced: %d sent, %d already there, %d refused",
                    report.sent,
                    report.replayed,
                    report.rejected,
                )
        await asyncio.sleep(next_delay(tracker.failures_in_a_row, interval, max_backoff))
