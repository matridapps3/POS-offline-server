"""Keeping the local database small, and spotting bills that are stuck.

Cleanup: a bill Railway has confirmed and the kitchen has finished has done its
job here; Railway holds the record. After a while it is deleted so the file on
the counter PC does not grow for ever. Bills still waiting, and bills Railway
refused, are never deleted: those need a person.

Stuck: a bill that has waited long past an outage, while the internet is up,
means something is wrong with sending, and the owner should hear about it.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from .health import HealthMonitor
from .store import BillStore

log = logging.getLogger("offline_server.housekeeping")

CLEANUP_EVERY_SECONDS = 6 * 3600


def cleanup_once(store: BillStore, keep_days: float, now: datetime | None = None) -> int:
    """Delete synced bills older than keep_days, tapped in the kitchen or not. Answers how many."""
    before = (now or datetime.now(UTC)) - timedelta(days=keep_days)
    gone = store.purge_sent(before)
    if gone:
        log.info("cleanup: %d old synced bill(s) removed", gone)
    return gone


async def cleanup_loop(store: BillStore, keep_days: float) -> None:
    """Clean up at start, then every few hours, until the server stops."""
    while True:
        try:
            cleanup_once(store, keep_days)
        except Exception:
            log.exception("cleanup failed, will try again later")
        await asyncio.sleep(CLEANUP_EVERY_SECONDS)


def stuck_report(store: BillStore, monitor: HealthMonitor, stuck_after_minutes: float) -> dict:
    """How long the oldest bill has waited, and whether that counts as stuck.

    Waiting during an outage is normal, so a bill only counts as stuck while
    the internet is up. Refused bills always need attention.
    """
    oldest = store.oldest_waiting()
    waited = (datetime.now(UTC) - oldest).total_seconds() if oldest else 0
    stuck = bool(oldest) and monitor.mode == "online" and waited > stuck_after_minutes * 60
    rejected = store.count("rejected")
    return {
        "oldest_waiting_at": oldest,
        "oldest_waiting_seconds": round(waited),
        "stuck": stuck,
        "needs_attention": stuck or rejected > 0,
    }
