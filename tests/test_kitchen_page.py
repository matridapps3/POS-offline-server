"""The kitchen tablet's address. With the cafe hub and the POS installed (the
normal install), /kitchen opens the POS's own Kitchen Display, because the
older page only lists the website's manual offline bills and stays empty for
orders made through the hub (found in the 4 Dec 2026 live test).
"""

import threading

from fastapi.testclient import TestClient

from offline_server.app import create_app
from offline_server.config import Settings
from offline_server.db import open_db
from offline_server.hub.store import HubStore
from offline_server.store import MemoryBillStore

TABLET = ("192.168.1.40", 51000)


def _app(tmp_path, *, pos=True, hub=True):
    pos_dir = tmp_path / "pos"
    if pos:
        pos_dir.mkdir()
        (pos_dir / "index.html").write_text("<!doctype html><title>POS</title>", encoding="utf-8")
    cfg = Settings(_env_file=None, lan_password="kitchen-pass", main_server_url="", pos_dir=str(pos_dir),
                   db_path=str(tmp_path / "s.db"))
    hub_store = HubStore(open_db(str(tmp_path / "hub.db"), "k" * 32), threading.Lock()) if hub else None
    return create_app(cfg, store=MemoryBillStore(), hub_store=hub_store)


def test_kitchen_opens_the_pos_kitchen_display_on_a_tablet(tmp_path):
    with TestClient(_app(tmp_path), client=TABLET, base_url="http://192.168.1.10:8765") as c:
        r = c.get("/kitchen", follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["location"] == "/#kds"
        # The POS page it lands on opens for the tablet with no password; its
        # /api calls are checked against the kitchen login instead.
        assert c.get("/").status_code == 200


def test_the_older_bills_page_is_still_there(tmp_path):
    with TestClient(_app(tmp_path), client=TABLET, base_url="http://192.168.1.10:8765") as c:
        page = c.get("/kitchen/bills")
        assert page.status_code == 200
        assert "/kitchen/orders" in page.text and "x-offline-password" in page.text
        assert c.get("/kitchen/orders").status_code == 401, "its data still needs the password"


def test_without_the_pos_installed_kitchen_is_the_older_page(tmp_path):
    with TestClient(_app(tmp_path, pos=False), client=TABLET, base_url="http://192.168.1.10:8765") as c:
        page = c.get("/kitchen", follow_redirects=False)
        assert page.status_code == 200 and "/kitchen/orders" in page.text


def test_without_the_hub_kitchen_is_the_older_page(tmp_path):
    with TestClient(_app(tmp_path, hub=False), client=TABLET, base_url="http://192.168.1.10:8765") as c:
        page = c.get("/kitchen", follow_redirects=False)
        assert page.status_code == 200 and "/kitchen/orders" in page.text
