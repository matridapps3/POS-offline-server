"""GET /kitchen: the kitchen screen during an outage, served by this server.

The live POS website cannot reach this server from another device: browsers
block an HTTPS site from calling a plain address on the Wi-Fi. So the kitchen
tablet opens this page straight from the counter PC instead, at
http://<counter PC address>:8765/kitchen, and everything stays on the cafe's
own network. The page holds no data itself; it asks for the LAN password and
then reads /kitchen/orders like any other caller.
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter()

PAGE = Path(__file__).resolve().parent.parent / "static" / "kitchen.html"


@router.get("/kitchen", response_class=HTMLResponse)
def kitchen_page():
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})
