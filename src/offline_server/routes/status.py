"""GET /status: the one call the POS and kitchen screen poll.

It answers even when everything else is wrong, so "no answer" always means
this server itself is down, never that it is merely unsure about Railway.
"""

from importlib.metadata import version

from fastapi import APIRouter, Request

from ..schemas import BILL_FORMAT

router = APIRouter()

VERSION = version("offline-server")


@router.get("/status")
def status(request: Request):
    monitor = request.app.state.monitor
    store = request.app.state.store
    return {
        "alive": True,
        # online / offline / unknown: what the watcher last decided about Railway.
        "mode": monitor.mode,
        "mode_since": monitor.mode_since,
        "last_check_at": monitor.last_check_at,
        "last_ok_at": monitor.last_ok_at,
        "waiting_bills": store.count_waiting(),
        "version": VERSION,
        "bill_format": BILL_FORMAT,
    }
