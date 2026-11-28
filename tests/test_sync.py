"""Sending to Railway, against a fake Railway that answers like the real route."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from offline_server.schemas import OfflineBill
from offline_server.store import MemoryBillStore
from offline_server.sync import KEY_HEADER, SyncFailed, device_of, drain, next_delay, sync_once

RAW = json.loads((Path(__file__).parent / "fixtures" / "pos_bills.json").read_text())
KEY = "test-key"
BASE = "https://main.test"


def store_with(n: int) -> MemoryBillStore:
    s = MemoryBillStore()
    for raw in RAW[:n]:
        s.add(OfflineBill.model_validate(raw))
    return s


class FakeRailway:
    """Answers POST /api/offline/sync. `verdict(bill)` decides each bill:
    "ok", "replay", "refuse", "retry" or "skip" (left out of the answer)."""

    def __init__(self, verdict=lambda bill: "ok", status=200):
        self.verdict = verdict
        self.status = status
        self.calls: list[dict] = []
        self.next_id = 1000

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/offline/sync"
        body = json.loads(request.content)
        self.calls.append({"key": request.headers.get(KEY_HEADER), **body})
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"})
        results = []
        for bill in body["bills"]:
            v = self.verdict(bill)
            if v in ("ok", "replay"):
                self.next_id += 1
                results.append(
                    {"ref": bill["ref"], "ok": True, "replay": v == "replay", "order_id": self.next_id}
                )
            elif v == "refuse":
                results.append(
                    {"ref": bill["ref"], "ok": False, "error": f"{bill['ref']}: the bill does not add up"}
                )
            elif v == "retry":
                results.append(
                    {"ref": bill["ref"], "ok": False, "retry": True, "error": "could not be stored"}
                )
        return httpx.Response(200, json={"results": results, "stored": len(results)})


def run(store, railway, batch=50, use_drain=False):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(railway)) as client:
            fn = drain if use_drain else sync_once
            return await fn(store, client, BASE, KEY, batch)

    return asyncio.run(go())


def test_confirmed_bills_are_marked_sent_with_railways_order_id():
    store, railway = store_with(3), FakeRailway()
    report = run(store, railway)
    assert report.sent == 3
    assert store.count("waiting") == 0 and store.count("sent") == 3
    assert store.get(RAW[0]["ref"]).order_id == 1001


def test_the_key_and_the_bill_shape_reach_railway():
    store, railway = store_with(1), FakeRailway()
    run(store, railway)
    [call] = railway.calls
    assert call["key"] == KEY
    assert call["device"] == "K7QX"
    sent = call["bills"][0]
    assert sent["ref"] == RAW[0]["ref"]
    assert sent["totals"] == RAW[0]["totals"]
    assert sent["lines"][0]["unit_price_paise"] == RAW[0]["lines"][0]["unit_price_paise"]


def test_a_replay_counts_as_sent():
    store = store_with(2)
    report = run(store, FakeRailway(lambda b: "replay"))
    assert report.replayed == 2 and store.count("sent") == 2


def test_refused_bills_are_rejected_and_kept_others_still_go():
    bad = RAW[1]["ref"]
    store = store_with(3)
    report = run(store, FakeRailway(lambda b: "refuse" if b["ref"] == bad else "ok"))
    assert report.sent == 2 and report.rejected == 1
    assert store.get(bad).sync_state == "rejected"
    assert "add up" in store.get(bad).reject_reason


def test_railway_trouble_with_one_bill_leaves_it_waiting():
    flaky = RAW[0]["ref"]
    store = store_with(2)
    run(store, FakeRailway(lambda b: "retry" if b["ref"] == flaky else "ok"))
    assert store.get(flaky).sync_state == "waiting"
    assert store.count("sent") == 1


def test_a_bill_railway_does_not_mention_stays_waiting():
    quiet = RAW[0]["ref"]
    store = store_with(2)
    run(store, FakeRailway(lambda b: "skip" if b["ref"] == quiet else "ok"))
    assert store.get(quiet).sync_state == "waiting"


@pytest.mark.parametrize("status", [401, 403, 500, 502, 400])
def test_a_failed_send_marks_nothing(status):
    store = store_with(3)
    with pytest.raises(SyncFailed):
        run(store, FakeRailway(status=status))
    assert store.count("waiting") == 3


def test_a_wrong_key_says_so():
    with pytest.raises(SyncFailed, match="key"):
        run(store_with(1), FakeRailway(status=401))


def test_no_network_marks_nothing():
    def down(request):
        raise httpx.ConnectError("no route", request=request)

    store = store_with(2)
    with pytest.raises(SyncFailed, match="could not reach"):
        run(store, down)
    assert store.count("waiting") == 2


def test_drain_sends_every_batch_oldest_first():
    store, railway = store_with(7), FakeRailway()
    report = run(store, railway, batch=3, use_drain=True)
    assert report.sent == 7 and store.count("waiting") == 0
    assert [len(c["bills"]) for c in railway.calls] == [3, 3, 1]
    order = [b["ref"] for c in railway.calls for b in c["bills"]]
    assert order == [b["ref"] for b in RAW[:7]]


def test_drain_stops_instead_of_spinning_when_nothing_can_be_stored():
    store, railway = store_with(4), FakeRailway(lambda b: "retry")
    with pytest.raises(SyncFailed):
        run(store, railway, batch=10, use_drain=True)
    assert len(railway.calls) == 1
    assert store.count("waiting") == 4


def test_bills_from_two_tills_go_in_separate_sends():
    store = MemoryBillStore()
    a = OfflineBill.model_validate(RAW[0])
    b = OfflineBill.model_validate({**RAW[1], "ref": "ZZ99-1", "device": "ZZ99"})
    store.add(a)
    store.add(b)
    railway = FakeRailway()
    run(store, railway)
    assert sorted(c["device"] for c in railway.calls) == ["K7QX", "ZZ99"]


def test_device_falls_back_to_the_ref():
    bill = OfflineBill.model_validate({**RAW[0], "device": None})
    assert device_of(bill) == "K7QX"


def test_retry_gaps_double_and_stop_at_the_ceiling():
    assert next_delay(0, 10, 300) == 10
    assert next_delay(1, 10, 300) == 20
    assert next_delay(2, 10, 300) == 40
    assert next_delay(10, 10, 300) == 300
