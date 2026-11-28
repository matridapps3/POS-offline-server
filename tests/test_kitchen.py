"""The kitchen routes, through a real app."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from offline_server.app import create_app
from offline_server.config import Settings
from offline_server.store import MemoryBillStore

RAW = json.loads((Path(__file__).parent / "fixtures" / "pos_bills.json").read_text())


@pytest.fixture
def client():
    # The fixture bills are days old; a wide window keeps them on the board here.
    config = Settings(_env_file=None, main_server_url="", kitchen_window_hours=24 * 365)
    with TestClient(create_app(config, MemoryBillStore())) as c:
        for raw in RAW[:3]:
            assert c.post("/orders", json=raw).status_code == 201
        yield c


def test_open_orders_come_oldest_first_with_what_to_cook(client):
    tickets = client.get("/kitchen/orders").json()
    assert [t["ref"] for t in tickets] == [b["ref"] for b in RAW[:3]]
    first = tickets[0]
    assert first["status"] == "new"
    assert first["lines"][0]["name"] == RAW[0]["lines"][0]["name"]
    assert first["lines"][0]["qty"] == RAW[0]["lines"][0]["qty"]


def test_moving_forward_works_and_done_leaves_the_list(client):
    ref = RAW[0]["ref"]
    assert (
        client.post(f"/kitchen/orders/{ref}/status", json={"status": "preparing"}).json()["status"]
        == "preparing"
    )
    assert client.post(f"/kitchen/orders/{ref}/status", json={"status": "done"}).status_code == 200
    assert ref not in [t["ref"] for t in client.get("/kitchen/orders").json()]


def test_moving_back_is_refused_and_says_where_it_is(client):
    ref = RAW[0]["ref"]
    client.post(f"/kitchen/orders/{ref}/status", json={"status": "ready"})
    res = client.post(f"/kitchen/orders/{ref}/status", json={"status": "preparing"})
    assert res.status_code == 409
    assert res.json()["detail"]["status"] == "ready"


def test_a_double_tap_is_fine(client):
    ref = RAW[0]["ref"]
    client.post(f"/kitchen/orders/{ref}/status", json={"status": "ready"})
    assert client.post(f"/kitchen/orders/{ref}/status", json={"status": "ready"}).status_code == 200


def test_unknown_bill_and_unknown_step_are_refused(client):
    assert client.post("/kitchen/orders/ZZ-1/status", json={"status": "ready"}).status_code == 404
    res = client.post(f"/kitchen/orders/{RAW[0]['ref']}/status", json={"status": "eaten"})
    assert res.status_code == 422


def test_status_counts_sent_and_rejected_and_lists_rejected(client):
    store = client.app.state.store
    store.mark_sent(RAW[0]["ref"], order_id=7)
    store.mark_rejected(RAW[1]["ref"], "the GST does not match the bill")
    body = client.get("/status").json()
    assert (body["waiting_bills"], body["sent_bills"], body["rejected_bills"]) == (1, 1, 1)
    assert body["sync_enabled"] is False
    [row] = client.get("/status/rejected").json()
    assert row["ref"] == RAW[1]["ref"] and "GST" in row["reason"]
