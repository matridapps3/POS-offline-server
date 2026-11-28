"""POST /orders: the counter hands over a bill made during an outage.

The POS has already priced, numbered and printed the bill. This route only
checks it the way Railway will, and keeps it. Sending the same bill again is
safe and answers the first save, because a till retries whenever it is not
sure the first send landed.
"""

from fastapi import APIRouter, HTTPException, Request, Response, status

from .. import catalog
from ..schemas import OfflineBill, SavedBill

router = APIRouter()


@router.post("/orders", response_model=SavedBill, status_code=status.HTTP_201_CREATED)
def save_order(bill: OfflineBill, request: Request, response: Response):
    store = request.app.state.store
    if store.add(bill):
        copy = catalog.load(store)
        warnings = catalog.price_drift(copy["menu"], bill) if copy else []
        return SavedBill(ref=bill.ref, replay=False, placed_at=bill.placed_at, warnings=warnings)

    had = store.get(bill.ref)
    if had is not None and had.bill != bill:
        # Same ref, different bill: the till's counter was reset or two tills
        # share an id. Keeping either silently would lose money from the books.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{bill.ref} is already saved as a different bill. Has this till's counter been reset?",
        )
    response.status_code = status.HTTP_200_OK
    return SavedBill(ref=bill.ref, replay=True, placed_at=bill.placed_at)
