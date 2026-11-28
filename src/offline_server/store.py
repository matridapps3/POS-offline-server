"""Where offline bills are kept: the boundary the database plugs into.

Routes and the sync loop only ever talk to a BillStore. MemoryBillStore below
keeps everything in memory and is what the tests use. The encrypted database
replaces it by providing the same methods, so nothing else changes when it
arrives.

Each saved bill carries two separate progress markers:
  - sync_state: waiting -> sent, or waiting -> rejected. Whether Railway has
    the bill. Moved only by the sync loop, only on Railway's answer.
  - kitchen_status: new -> preparing -> ready -> done. Where the food is.
    Moved only by the kitchen screen, and only forwards.

Rules any store must keep:
  - add() is one atomic step. Checking for the ref and saving the bill must
    not be two separate steps, or two copies of one bill arriving together
    both get saved (in SQL: a UNIQUE ref and INSERT ... ON CONFLICT DO NOTHING);
  - a ref, once saved, is never overwritten;
  - every bill starts as waiting and new;
  - waiting() and kitchen_open() answer oldest first, by placed_at then ref;
  - kitchen status never moves backwards (in SQL: compare inside the UPDATE's
    WHERE clause, so two tablets tapping at once cannot undo each other).
"""

import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal, Protocol

from .schemas import OfflineBill

SyncState = Literal["waiting", "sent", "rejected"]
KitchenStatus = Literal["new", "preparing", "ready", "done"]
KITCHEN_STEPS: tuple[KitchenStatus, ...] = ("new", "preparing", "ready", "done")


@dataclass(frozen=True)
class StoredBill:
    bill: OfflineBill
    received_at: datetime
    sync_state: SyncState = "waiting"
    kitchen_status: KitchenStatus = "new"
    # Railway's order id once it confirmed the bill.
    order_id: int | None = None
    # Why Railway refused it, for the owner to read.
    reject_reason: str | None = None
    # When Railway confirmed it, so cleanup can tell an old sent bill.
    synced_at: datetime | None = None


class BillStore(Protocol):
    def add(self, bill: OfflineBill) -> bool:
        """Save the bill. True if it was new, False if the ref was already saved."""
        ...

    def get(self, ref: str) -> StoredBill | None:
        """The saved bill and its progress, or None."""
        ...

    def count(self, state: SyncState) -> int:
        """How many bills are in this sync state."""
        ...

    def waiting(self, limit: int) -> list[OfflineBill]:
        """Up to `limit` bills Railway has not confirmed yet, oldest first."""
        ...

    def mark_sent(self, ref: str, order_id: int) -> None:
        """Railway confirmed the bill. Only ever called with Railway's answer."""
        ...

    def mark_rejected(self, ref: str, reason: str) -> None:
        """Railway refused the bill for good. Kept, never deleted."""
        ...

    def rejected(self) -> list[StoredBill]:
        """Every refused bill, oldest first, for the owner to check."""
        ...

    def kitchen_open(self, since: datetime | None = None) -> list[StoredBill]:
        """Bills the kitchen has not marked done, oldest first. With `since`,
        only bills placed from then on: a ticket nobody tapped days ago is not
        food anyone is still waiting for."""
        ...

    def set_kitchen_status(self, ref: str, status: KitchenStatus) -> KitchenStatus | None:
        """Move the bill to `status` if that is forwards. Answers the status it
        ends on (unchanged when the move was backwards), or None if no such bill."""
        ...

    def oldest_waiting(self) -> datetime | None:
        """When the oldest bill still waiting for Railway was placed, or None."""
        ...

    def purge_sent(self, before: datetime) -> int:
        """Delete bills Railway confirmed before `before`, finished in the
        kitchen or not (by then the food is long served and Railway holds the
        record). Waiting and rejected bills are never deleted. Answers how many."""
        ...

    def requeue(self, ref: str) -> bool:
        """Put a refused bill back in line to be sent again, once whatever made
        Railway refuse it is put right. True if it was refused and now waits."""
        ...

    def save_catalog(self, kind: str, body: dict, fetched_at: datetime) -> None:
        """Keep the latest copy of one part of the live catalogue (the menu, the
        tables, the bill settings) exactly as Railway sent it."""
        ...

    def load_catalog(self, kind: str) -> tuple[dict, datetime] | None:
        """The saved copy and when it was fetched, or None if never fetched."""
        ...


def is_forward(current: KitchenStatus, wanted: KitchenStatus) -> bool:
    """True when `wanted` is later than `current` in the kitchen steps."""
    return KITCHEN_STEPS.index(wanted) > KITCHEN_STEPS.index(current)


def _oldest_first(row: StoredBill) -> tuple[datetime, str]:
    return (row.bill.placed_at, row.bill.ref)


class MemoryBillStore:
    """Bills in a dict. Lost on restart, so for tests and development only."""

    def __init__(self) -> None:
        self._rows: dict[str, StoredBill] = {}
        self._catalog: dict[str, tuple[dict, datetime]] = {}
        # FastAPI runs plain route functions on several threads at once, and
        # the sync loop runs beside them, so every read and write is locked.
        self._lock = threading.Lock()

    def add(self, bill: OfflineBill) -> bool:
        with self._lock:
            if bill.ref in self._rows:
                return False
            self._rows[bill.ref] = StoredBill(bill=bill, received_at=datetime.now(UTC))
            return True

    def get(self, ref: str) -> StoredBill | None:
        with self._lock:
            return self._rows.get(ref)

    def count(self, state: SyncState) -> int:
        with self._lock:
            return sum(1 for r in self._rows.values() if r.sync_state == state)

    def waiting(self, limit: int) -> list[OfflineBill]:
        with self._lock:
            rows = sorted((r for r in self._rows.values() if r.sync_state == "waiting"), key=_oldest_first)
            return [r.bill for r in rows[:limit]]

    def mark_sent(self, ref: str, order_id: int) -> None:
        with self._lock:
            row = self._rows.get(ref)
            if row is not None:
                self._rows[ref] = replace(
                    row, sync_state="sent", order_id=order_id, reject_reason=None, synced_at=datetime.now(UTC)
                )

    def mark_rejected(self, ref: str, reason: str) -> None:
        with self._lock:
            row = self._rows.get(ref)
            if row is not None and row.sync_state != "sent":
                self._rows[ref] = replace(row, sync_state="rejected", reject_reason=reason)

    def rejected(self) -> list[StoredBill]:
        with self._lock:
            return sorted((r for r in self._rows.values() if r.sync_state == "rejected"), key=_oldest_first)

    def kitchen_open(self, since: datetime | None = None) -> list[StoredBill]:
        with self._lock:
            rows = (
                r
                for r in self._rows.values()
                if r.kitchen_status != "done" and (since is None or r.bill.placed_at >= since)
            )
            return sorted(rows, key=_oldest_first)

    def set_kitchen_status(self, ref: str, status: KitchenStatus) -> KitchenStatus | None:
        with self._lock:
            row = self._rows.get(ref)
            if row is None:
                return None
            if is_forward(row.kitchen_status, status):
                self._rows[ref] = replace(row, kitchen_status=status)
                return status
            return row.kitchen_status

    def oldest_waiting(self) -> datetime | None:
        with self._lock:
            times = [r.bill.placed_at for r in self._rows.values() if r.sync_state == "waiting"]
            return min(times) if times else None

    def purge_sent(self, before: datetime) -> int:
        with self._lock:
            old = [
                ref
                for ref, r in self._rows.items()
                if r.sync_state == "sent" and r.synced_at and r.synced_at < before
            ]
            for ref in old:
                del self._rows[ref]
            return len(old)

    def requeue(self, ref: str) -> bool:
        with self._lock:
            row = self._rows.get(ref)
            if row is None or row.sync_state != "rejected":
                return False
            self._rows[ref] = replace(row, sync_state="waiting", reject_reason=None)
            return True

    def save_catalog(self, kind: str, body: dict, fetched_at: datetime) -> None:
        with self._lock:
            self._catalog[kind] = (body, fetched_at)

    def load_catalog(self, kind: str) -> tuple[dict, datetime] | None:
        with self._lock:
            return self._catalog.get(kind)
