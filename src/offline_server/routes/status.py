"""GET /status: the one call the POS and kitchen screen poll.
GET /status/rejected: bills Railway refused, for the owner to check.

/status answers even when everything else is wrong, so "no answer" always
means this server itself is down, never that it is merely unsure about Railway.
"""

from importlib.metadata import version

from fastapi import APIRouter, HTTPException, Request

from ..db import SCHEMA_VERSION
from ..housekeeping import stuck_report
from ..schemas import BILL_FORMAT

router = APIRouter()

VERSION = version("offline-server")


@router.get("/status")
def status(request: Request):
    monitor = request.app.state.monitor
    store = request.app.state.store
    sync = request.app.state.sync
    hub = _hub(request)
    report = stuck_report(store, monitor, request.app.state.config.stuck_after_minutes)
    if hub and hub["needs_attention"]:
        # An order the hub could not hand back needs a person, like a refused bill.
        report["needs_attention"] = True
    return {
        "alive": True,
        # online / offline / unknown: what the watcher last decided about Railway.
        "mode": monitor.mode,
        "mode_since": monitor.mode_since,
        "last_check_at": monitor.last_check_at,
        "last_ok_at": monitor.last_ok_at,
        "waiting_bills": store.count("waiting"),
        "sent_bills": store.count("sent"),
        "rejected_bills": store.count("rejected"),
        # False when no key is set: bills are kept but never sent.
        "sync_enabled": request.app.state.sync_enabled,
        "last_sync_at": sync.last_success_at,
        "last_sync_error": sync.last_error,
        # Bills waiting far too long while online, or refused by Railway.
        **report,
        # The menu copy: when it last arrived, and why it did not if it failed.
        "catalog_fetched_at": request.app.state.catalog.last_success_at or _saved_catalog_time(store),
        "catalog_error": request.app.state.catalog.last_error,
        "version": VERSION,
        # The POS compares this with its own, and warns if they differ.
        "bill_format": BILL_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "hub": hub,
    }


def _hub(request: Request) -> dict | None:
    """The cafe hub: whether it is passing calls to live or serving the cafe
    itself, how fresh its copy of live is, and orders still to go back."""
    hub = request.app.state.hub_store
    gateway = request.app.state.gateway
    if hub is None:
        return None
    mirror = request.app.state.mirror
    problems = hub.problem_orders()
    return {
        "serving_locally": gateway.serving_locally() if gateway else None,
        "copy_fetched_at": hub.get_meta("state:fetched_at"),
        "copy_error": mirror.last_refresh_error,
        # Seconds this PC's clock is ahead of live's (negative: behind).
        "clock_skew_seconds": hub.get_meta("state:clock_skew"),
        "waiting_orders": hub.count_orders("waiting"),
        "push_error": mirror.last_push_error,
        "last_push_at": mirror.last_push_at,
        "problem_orders": problems,
        "needs_attention": bool(problems),
    }


def _saved_catalog_time(store):
    saved = store.load_catalog("menu")
    return saved[1] if saved else None


@router.post("/status/rejected/{ref}/retry")
def retry_rejected(ref: str, request: Request):
    """Send a refused bill again, once whatever made Railway refuse it is put
    right. Without this a refused bill could only ever sit here."""
    if not request.app.state.store.requeue(ref):
        raise HTTPException(status_code=404, detail=f"{ref} is not a refused bill on this server")
    return {"ref": ref, "sync_state": "waiting"}


@router.get("/status/rejected")
def rejected(request: Request):
    return [
        {
            "ref": row.bill.ref,
            "invoice_no": row.bill.invoice_no,
            "placed_at": row.bill.placed_at,
            "total_paise": row.bill.totals.total_paise,
            "reason": row.reject_reason,
        }
        for row in request.app.state.store.rejected()
    ]


# ------------------------------------------------------------------ stuck orders
#
# An order from an outage that live refused, or that clashed with a change
# made on live meanwhile, waits here for a person. These are the two ways out,
# for the owner or a manager signed in on a till.


def _manager(request: Request) -> dict:
    hub = getattr(request.app.state, "hub_store", None)
    if hub is None:
        raise HTTPException(status_code=503, detail="The cafe hub is still starting")
    auth = request.headers.get("authorization") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else None
    staff = hub.session(token)
    if not staff or staff.get("role") not in ("owner", "manager"):
        raise HTTPException(status_code=403, detail="Only the owner or a manager can do that")
    return staff


@router.post("/status/orders/{order_id}/retry")
def retry_order(order_id: int, request: Request):
    """Send it to live again, once whatever stopped it is put right."""
    _manager(request)
    if not request.app.state.hub_store.retry_order(order_id):
        raise HTTPException(status_code=404, detail="That order is not waiting for a decision")
    return {"id": order_id, "sync_state": "waiting"}


@router.post("/status/orders/{order_id}/use-live")
def use_live(order_id: int, request: Request):
    """Keep live's version of an order that clashed: the counter PC's change
    to it is dropped and live's copy comes back with the next refresh. Only for
    orders that also exist on live; one made at the counter PC during the
    outage can only be sent again."""
    _manager(request)
    if not request.app.state.hub_store.discard_order(order_id):
        raise HTTPException(
            status_code=409,
            detail="Only an order that is also on live can be put back to live's version. Send this one again instead.",
        )
    return {"id": order_id, "discarded": True}
