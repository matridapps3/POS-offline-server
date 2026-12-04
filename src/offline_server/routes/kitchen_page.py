"""GET /kitchen: the address the kitchen tablet is given for an outage.

With the cafe hub running and the POS installed on this PC (the normal
install), the kitchen works from the POS's own Kitchen Display, the same
board it uses every day, served by this PC at http://<counter PC>:8765/.
/kitchen sends the tablet there, so a tablet set up with the old address
keeps working: it signs in with the kitchen login and lands on the board.

The older kitchen page is still served at /kitchen/bills. It only lists bills
the live POS website queued in its manual "offline billing" mode
(/kitchen/orders), never orders made through the hub, so it is no longer
where the kitchen should look during an outage. It is also what /kitchen
shows on a PC without the hub or the POS installed. The page holds no data
itself; it asks for the LAN password and then reads /kitchen/orders.
"""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

router = APIRouter()

PAGE = Path(__file__).resolve().parent.parent / "static" / "kitchen.html"
# The POS opens the screen named after the # (App.jsx, "kds").
POS_KITCHEN = "/#kds"


def _bills_page() -> HTMLResponse:
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})


def _pos_installed(request: Request) -> bool:
    if getattr(request.app.state, "hub_store", None) is None:
        return False
    config = getattr(request.app.state, "config", None)
    pos_dir = config.pos_dir_path if config is not None else None
    return bool(pos_dir and (pos_dir / "index.html").is_file())


@router.get("/kitchen", response_class=HTMLResponse)
def kitchen_page(request: Request) -> Response:
    if _pos_installed(request):
        return RedirectResponse(POS_KITCHEN, status_code=302, headers={"Cache-Control": "no-cache"})
    return _bills_page()


@router.get("/kitchen/bills", response_class=HTMLResponse)
def kitchen_bills_page():
    return _bills_page()
