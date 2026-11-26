"""Where offline bills are kept: the boundary the database plugs into.

Routes only ever talk to a BillStore. MemoryBillStore below keeps bills in
memory and is what the tests use. The encrypted database replaces it by
providing the same three methods, so no route changes when it arrives.

Rules any store must keep:
  - add() is one atomic step. Checking for the ref and saving the bill must
    not be two separate steps, or two copies of one bill arriving together
    both get saved (in SQL: a UNIQUE ref and INSERT ... ON CONFLICT DO NOTHING);
  - a ref, once saved, is never overwritten;
  - every bill starts as waiting, meaning not yet confirmed by Railway.
"""

import threading
from typing import Protocol

from .schemas import OfflineBill


class BillStore(Protocol):
    def add(self, bill: OfflineBill) -> bool:
        """Save the bill. True if it was new, False if the ref was already saved."""
        ...

    def get(self, ref: str) -> OfflineBill | None:
        """The bill saved under this ref, or None."""
        ...

    def count_waiting(self) -> int:
        """How many bills have not been confirmed by Railway yet."""
        ...


class MemoryBillStore:
    """Bills in a dict. Lost on restart, so for tests and development only."""

    def __init__(self) -> None:
        self._bills: dict[str, OfflineBill] = {}
        # FastAPI runs plain route functions on several threads at once, so
        # the check and the save happen under one lock.
        self._lock = threading.Lock()

    def add(self, bill: OfflineBill) -> bool:
        with self._lock:
            if bill.ref in self._bills:
                return False
            self._bills[bill.ref] = bill
            return True

    def get(self, ref: str) -> OfflineBill | None:
        with self._lock:
            return self._bills.get(ref)

    def count_waiting(self) -> int:
        # Nothing is sent to Railway until the sync step exists, so every
        # saved bill is still waiting.
        with self._lock:
            return len(self._bills)
