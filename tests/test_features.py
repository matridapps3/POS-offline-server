"""The menu copy, price warnings, the LAN password, the kitchen page, stuck
bills and cleanup."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from offline_server import catalog
from offline_server.app import create_app
from offline_server.config import Settings
from offline_server.health import HealthMonitor
from offline_server.housekeeping import cleanup_once, stuck_report
from offline_server.schemas import OfflineBill
from offline_server.store import MemoryBillStore
from offline_server.sync import KEY_HEADER

RAW = json.loads((Path(__file__).parent / "fixtures" / "pos_bills.json").read_text())
BILL = OfflineBill.model_validate(RAW[0])
KEY = "test-key"
BASE = "https://main.test"


def menu_matching(bill: OfflineBill, *, off_by: int = 0) -> dict:
    """A menu copy whose prices agree with the bill, give or take off_by."""
    variants, combos = {}, {}
    for line in bill.lines:
        addons = sum(a.price_paise for a in line.addons)
        if line.variant_id is not None:
            variants[str(line.variant_id)] = {
                "id": line.variant_id,
                "price_paise": line.unit_price_paise - addons + off_by,
            }
        else:
            combos[str(line.combo_id)] = {"id": line.combo_id, "price_paise": line.unit_price_paise + off_by}
    return {"items": [], "variants": variants, "combos": combos}


def catalog_body(menu: dict) -> dict:
    return {
        "menu": menu,
        "tables": [1, 2, 3],
        "bill": {"cafe_name": "Test"},
        "fetched_at": "2026-11-28T00:00:00Z",
    }


# ------------------------------------------------------------------ catalogue


def test_the_catalogue_is_fetched_with_the_key_and_kept_whole():
    seen = {}

    def railway(request: httpx.Request) -> httpx.Response:
        seen["path"], seen["key"] = request.url.path, request.headers.get(KEY_HEADER)
        return httpx.Response(200, json=catalog_body(menu_matching(BILL)))

    store = MemoryBillStore()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(railway)) as client:
            body = await catalog.fetch_catalog(client, BASE, KEY)
        catalog.save(store, body, datetime.now(UTC))

    asyncio.run(go())
    assert seen == {"path": "/api/offline/catalog", "key": KEY}
    copy = catalog.load(store)
    assert copy["tables"] == [1, 2, 3]
    assert copy["bill"] == {"cafe_name": "Test"}
    assert copy["menu"] == menu_matching(BILL)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(401, json={}), "refused the offline server key"),
        (httpx.Response(500, json={}), "HTTP 500"),
        (httpx.Response(200, json={"menu": {}}), "missing part"),
    ],
)
def test_a_failed_fetch_says_why_and_keeps_the_old_copy(answer, message):
    store = MemoryBillStore()
    catalog.save(store, catalog_body({"items": ["old"]}), datetime.now(UTC))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: answer)) as client:
            await catalog.fetch_catalog(client, BASE, KEY)

    with pytest.raises(catalog.CatalogFailed, match=message):
        asyncio.run(go())
    assert catalog.load(store)["menu"] == {"items": ["old"]}


def test_prices_that_match_the_menu_raise_no_warning():
    assert catalog.price_drift(menu_matching(BILL), BILL) == []


def test_a_price_the_menu_disagrees_with_is_named_like_railway_names_it():
    warnings = catalog.price_drift(menu_matching(BILL, off_by=500), BILL)
    assert len(warnings) == len(BILL.lines)
    assert "the menu now says" in warnings[0] and BILL.lines[0].name in warnings[0]


def test_a_dish_gone_from_the_menu_is_named():
    assert catalog.price_drift({"variants": {}, "combos": {}}, BILL)[0].endswith("not on the menu any more")


# ------------------------------------------------------------------ the app


def app_client(store=None, **settings) -> TestClient:
    config = Settings(_env_file=None, main_server_url="", **settings)
    return TestClient(create_app(config, store or MemoryBillStore()))


def test_saving_a_bill_warns_about_prices_once_a_menu_copy_exists():
    store = MemoryBillStore()
    with app_client(store) as c:
        assert c.post("/orders", json=RAW[0]).json()["warnings"] == []
        catalog.save(
            store,
            catalog_body(menu_matching(OfflineBill.model_validate(RAW[1]), off_by=100)),
            datetime.now(UTC),
        )
        warned = c.post("/orders", json=RAW[1]).json()
        assert warned["warnings"] and "the menu now says" in warned["warnings"][0]


def test_the_catalogue_route_is_404_until_a_copy_arrives():
    store = MemoryBillStore()
    with app_client(store) as c:
        assert c.get("/catalog").status_code == 404
        catalog.save(store, catalog_body({"items": [1]}), datetime.now(UTC))
        body = c.get("/catalog").json()
        assert body["menu"] == {"items": [1]} and body["tables"] == [1, 2, 3]


def test_status_reports_stuck_bills_the_menu_copy_and_versions():
    with app_client() as c:
        body = c.get("/status").json()
    for key in (
        "stuck",
        "needs_attention",
        "oldest_waiting_seconds",
        "catalog_fetched_at",
        "schema_version",
        "bill_format",
    ):
        assert key in body
    assert body["stuck"] is False and body["needs_attention"] is False


# ------------------------------------------------------------------ the LAN password

TABLET = ("192.168.1.40", 51000)


def test_this_pc_needs_no_password():
    with app_client(lan_password="kitchen-pass") as c:
        assert c.get("/status").status_code == 200


def test_with_no_password_set_other_devices_get_nothing():
    config = Settings(_env_file=None, main_server_url="")
    with TestClient(create_app(config, MemoryBillStore()), client=TABLET) as c:
        r = c.get("/kitchen/orders")
        assert r.status_code == 403
        assert "LAN_PASSWORD" in r.json()["detail"]
        assert c.post("/orders", json=RAW[0]).status_code == 403


def test_another_device_needs_the_right_password():
    config = Settings(_env_file=None, main_server_url="", lan_password="kitchen-pass")
    with TestClient(create_app(config, MemoryBillStore()), client=TABLET) as c:
        assert c.get("/kitchen/orders").status_code == 401
        assert c.get("/kitchen/orders", headers={"x-offline-password": "wrong"}).status_code == 401
        ok = c.get("/kitchen/orders", headers={"x-offline-password": "kitchen-pass"})
        assert ok.status_code == 200


def test_the_kitchen_page_loads_for_a_tablet_but_holds_no_data():
    config = Settings(_env_file=None, main_server_url="", lan_password="kitchen-pass")
    with TestClient(create_app(config, MemoryBillStore()), client=TABLET) as c:
        page = c.get("/kitchen")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert "/kitchen/orders" in page.text and "x-offline-password" in page.text


# ------------------------------------------------------------------ stuck and cleanup


def test_a_bill_counts_as_stuck_only_while_the_internet_is_up():
    store = MemoryBillStore()
    store.add(BILL)
    monitor = HealthMonitor(switch_after=1)
    monitor.record(False)
    assert stuck_report(store, monitor, stuck_after_minutes=1)["stuck"] is False
    monitor.record(True)
    report = stuck_report(store, monitor, stuck_after_minutes=1)
    # The fixture bills were placed long ago, so this one has waited far too long.
    assert report["stuck"] is True and report["needs_attention"] is True


def test_cleanup_removes_only_what_is_old_enough():
    store = MemoryBillStore()
    store.add(BILL)
    store.mark_sent(BILL.ref, order_id=1)
    store.set_kitchen_status(BILL.ref, "done")
    assert cleanup_once(store, keep_days=30) == 0
    assert cleanup_once(store, keep_days=30, now=datetime.now(UTC) + timedelta(days=31)) == 1
    assert store.get(BILL.ref) is None


# ------------------------------------------------------------------ staying alive


def test_a_wifi_login_page_counts_as_no_internet_not_a_crash():
    from offline_server.health import check_once

    async def go(answer):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: answer)) as client:
            return await check_once(client, BASE, 1)

    assert asyncio.run(go(httpx.Response(200, json=["not", "health"]))) is False
    assert asyncio.run(go(httpx.Response(200, json="ok"))) is False
    assert asyncio.run(go(httpx.Response(200, text="<html>Hotel Wi-Fi login</html>"))) is False
    assert asyncio.run(go(httpx.Response(200, json={"ok": True}))) is True


def test_sending_survives_an_unexpected_error_and_tries_again():
    from offline_server.sync import SyncTracker, sync_loop

    store = MemoryBillStore()
    store.add(BILL)
    calls = {"n": 0}
    real_mark_sent = store.mark_sent

    def flaky(ref, order_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        real_mark_sent(ref, order_id)

    store.mark_sent = flaky

    def railway(request):
        body = json.loads(request.content)
        return httpx.Response(
            200, json={"results": [{"ref": b["ref"], "ok": True, "order_id": 9} for b in body["bills"]]}
        )

    monitor = HealthMonitor(switch_after=1)
    monitor.record(True)
    tracker = SyncTracker()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(railway)) as client:
            task = asyncio.create_task(
                sync_loop(
                    monitor,
                    store,
                    client,
                    tracker,
                    base_url=BASE,
                    key=KEY,
                    interval=0.05,
                    batch_size=50,
                    max_backoff=0.1,
                )
            )
            for _ in range(100):
                await asyncio.sleep(0.05)
                if store.count("sent") == 1:
                    break
            task.cancel()

    asyncio.run(go())
    assert calls["n"] >= 2, "the loop kept going after the first failure"
    assert store.count("sent") == 1


def test_a_refused_bill_can_be_sent_again_from_status():
    store = MemoryBillStore()
    store.add(BILL)
    store.mark_rejected(BILL.ref, "menu was wrong")
    with app_client(store) as c:
        assert c.post("/status/rejected/ZZ-1/retry").status_code == 404
        r = c.post(f"/status/rejected/{BILL.ref}/retry")
        assert r.status_code == 200 and r.json()["sync_state"] == "waiting"
        assert c.get("/status").json()["waiting_bills"] == 1


def test_a_bill_with_a_till_id_railway_would_refuse_is_refused_here():
    raw = dict(RAW[0], device="THIS-IS-FAR-TOO-LONG-FOR-RAILWAY")
    with app_client() as c:
        assert c.post("/orders", json=raw).status_code == 422


def test_a_page_reaching_this_pc_under_another_name_is_turned_away():
    # DNS rebinding: a call from this PC that names some other site.
    config = Settings(_env_file=None, main_server_url="")
    with TestClient(create_app(config, MemoryBillStore()), client=("127.0.0.1", 50000)) as c:
        assert c.get("/status", headers={"host": "127.0.0.1:8765"}).status_code == 200
        assert c.get("/status", headers={"host": "localhost:8765"}).status_code == 200
        assert c.get("/status", headers={"host": "evil.example:8765"}).status_code == 403
