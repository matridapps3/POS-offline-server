"""The two routes, through a real app with its own memory store."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from offline_server.app import create_app
from offline_server.config import Settings
from offline_server.schemas import BILL_FORMAT
from offline_server.store import MemoryBillStore

POS_BILLS = json.loads((Path(__file__).parent / "fixtures" / "pos_bills.json").read_text())
POS_SITE = "https://pos.example.test"


@pytest.fixture
def client():
    # No Railway address, so the watcher stays off and the tests stay offline.
    config = Settings(_env_file=None, main_server_url="", cors_origins=POS_SITE)
    with TestClient(create_app(config, MemoryBillStore())) as c:
        yield c


def test_status_answers_with_mode_and_counts(client):
    body = client.get("/status").json()
    assert body["alive"] is True
    assert body["mode"] == "unknown"
    assert body["waiting_bills"] == 0
    assert body["bill_format"] == BILL_FORMAT
    assert body["version"]


def test_a_new_bill_is_saved_and_counted(client):
    res = client.post("/orders", json=POS_BILLS[0])
    assert res.status_code == 201
    assert res.json()["replay"] is False
    assert client.get("/status").json()["waiting_bills"] == 1


def test_the_same_bill_twice_is_saved_once(client):
    client.post("/orders", json=POS_BILLS[0])
    again = client.post("/orders", json=POS_BILLS[0])
    assert again.status_code == 200
    assert again.json()["replay"] is True
    assert client.get("/status").json()["waiting_bills"] == 1


def test_a_reused_ref_with_a_different_bill_is_refused(client):
    client.post("/orders", json=POS_BILLS[0])
    other = copy.deepcopy(POS_BILLS[1])
    other["ref"] = POS_BILLS[0]["ref"]
    res = client.post("/orders", json=other)
    assert res.status_code == 409
    assert "reset" in res.json()["detail"]
    assert client.get("/status").json()["waiting_bills"] == 1


def test_a_bill_that_does_not_add_up_is_refused(client):
    bad = copy.deepcopy(POS_BILLS[0])
    bad["totals"]["tax_paise"] += 1
    res = client.post("/orders", json=bad)
    assert res.status_code == 422
    assert client.get("/status").json()["waiting_bills"] == 0


def test_one_bill_sent_many_times_at_once_is_saved_once(client):
    # The race the main server still has: many copies arriving together.
    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(lambda _: client.post("/orders", json=POS_BILLS[2]).status_code, range(16)))
    assert codes.count(201) == 1
    assert codes.count(200) == 15
    assert client.get("/status").json()["waiting_bills"] == 1


def test_the_pos_site_may_call_from_the_browser(client):
    res = client.options(
        "/orders",
        headers={
            "Origin": POS_SITE,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
            "Access-Control-Request-Private-Network": "true",
        },
    )
    assert res.status_code == 200
    assert res.headers["access-control-allow-origin"] == POS_SITE
    assert res.headers["access-control-allow-private-network"] == "true"


def test_other_sites_may_not(client):
    res = client.get("/status", headers={"Origin": "https://evil.example.test"})
    assert "access-control-allow-origin" not in res.headers
