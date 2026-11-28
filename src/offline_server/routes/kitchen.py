"""The kitchen during an outage: what to cook, and moving it along.

GET  /kitchen/orders               every bill not yet done, oldest first
POST /kitchen/orders/{ref}/status  move one bill forwards

Steps are new -> preparing -> ready -> done, and only ever forwards: a stale
tablet or a double tap can never drag a ticket back. Skipping ahead is fine
(straight from new to ready), the same as a busy kitchen does by hand.
Kitchen progress stays on this server; Railway stores offline bills as
already closed, since the food is long served by the time they reach it.
"""

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel

from ..store import KitchenStatus, StoredBill

router = APIRouter(prefix="/kitchen")


class TicketLine(BaseModel):
    name: str
    qty: int
    addons: list[str]
    note: str | None


class Ticket(BaseModel):
    ref: str
    invoice_no: str
    placed_at: datetime
    customer_name: str | None
    note: str | None
    status: KitchenStatus
    lines: list[TicketLine]


class StatusChange(BaseModel):
    status: KitchenStatus


class StatusAnswer(BaseModel):
    ref: str
    status: KitchenStatus


def ticket(row: StoredBill) -> Ticket:
    b = row.bill
    return Ticket(
        ref=b.ref,
        invoice_no=b.invoice_no,
        placed_at=b.placed_at,
        customer_name=b.customer_name,
        note=b.note,
        status=row.kitchen_status,
        lines=[
            TicketLine(name=line.name, qty=line.qty, addons=[a.name for a in line.addons], note=line.note)
            for line in b.lines
        ],
    )


@router.get("/orders", response_model=list[Ticket])
def open_orders(request: Request):
    since = datetime.now(UTC) - timedelta(hours=request.app.state.config.kitchen_window_hours)
    return [ticket(row) for row in request.app.state.store.kitchen_open(since)]


@router.post("/orders/{ref}/status", response_model=StatusAnswer)
def move_order(ref: str, change: StatusChange, request: Request):
    ended_on = request.app.state.store.set_kitchen_status(ref, change.status)
    if ended_on is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No bill {ref} on this server")
    if ended_on != change.status:
        # Asked to go backwards: refused, and the answer says where the ticket
        # really is so the tablet can catch up. Asking for the step it is
        # already on (a double tap) is not an error and lands below.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"ref": ref, "status": ended_on, "error": f"{ref} is already {ended_on}"},
        )
    return StatusAnswer(ref=ref, status=ended_on)
