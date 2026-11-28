"""GET /catalog: the copy of the live menu, tables and bill settings.

For the counter and the kitchen page during an outage. 404 until the first
copy has arrived from Railway, so a caller can tell "no copy" from "empty menu".
"""

from fastapi import APIRouter, HTTPException, Request, status

from .. import catalog

router = APIRouter()


@router.get("/catalog")
def get_catalog(request: Request):
    copy = catalog.load(request.app.state.store)
    if copy is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No copy of the menu yet: it arrives from Railway once the internet is up",
        )
    return copy
