"""The storage contract. Every test runs twice: once on the memory store and
once on the encrypted database store, which must behave exactly the same."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from offline_server.db import SqliteBillStore, open_db
from offline_server.schemas import OfflineBill
from offline_server.store import MemoryBillStore

RAW = json.loads((Path(__file__).parent / "fixtures" / "pos_bills.json").read_text())
BILLS = [OfflineBill.model_validate(b) for b in RAW[:6]]


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        s = MemoryBillStore()
    else:
        conn = open_db(str(tmp_path / "bills.db"), "test-key")
        request.addfinalizer(conn.close)
        s = SqliteBillStore(conn)
    # Saved out of order on purpose: answers must still come oldest first.
    for bill in reversed(BILLS):
        s.add(bill)
    return s


def test_new_bills_start_waiting_and_new(store):
    row = store.get(BILLS[0].ref)
    assert row.sync_state == "waiting"
    assert row.kitchen_status == "new"
    assert store.count("waiting") == len(BILLS)


def test_waiting_is_oldest_first_and_limited(store):
    assert [b.ref for b in store.waiting(3)] == [b.ref for b in BILLS[:3]]


def test_sent_bills_leave_the_queue(store):
    store.mark_sent(BILLS[0].ref, order_id=901)
    assert store.get(BILLS[0].ref).order_id == 901
    assert store.count("waiting") == len(BILLS) - 1
    assert store.count("sent") == 1
    assert BILLS[0].ref not in [b.ref for b in store.waiting(10)]


def test_rejected_bills_are_kept_with_the_reason(store):
    store.mark_rejected(BILLS[1].ref, "the GST does not match the bill")
    assert store.count("rejected") == 1
    [row] = store.rejected()
    assert row.reject_reason == "the GST does not match the bill"
    assert store.get(BILLS[1].ref) is not None


def test_a_sent_bill_is_never_turned_into_rejected(store):
    store.mark_sent(BILLS[0].ref, order_id=1)
    store.mark_rejected(BILLS[0].ref, "late answer")
    assert store.get(BILLS[0].ref).sync_state == "sent"


def test_kitchen_moves_forward_and_can_skip(store):
    ref = BILLS[0].ref
    assert store.set_kitchen_status(ref, "preparing") == "preparing"
    assert store.set_kitchen_status(ref, "done") == "done"
    assert ref not in [r.bill.ref for r in store.kitchen_open()]


def test_kitchen_never_moves_back(store):
    ref = BILLS[0].ref
    store.set_kitchen_status(ref, "ready")
    assert store.set_kitchen_status(ref, "preparing") == "ready"
    assert store.set_kitchen_status(ref, "new") == "ready"


def test_kitchen_unknown_bill_is_none(store):
    assert store.set_kitchen_status("ZZ-1", "ready") is None


def test_kitchen_open_is_oldest_first(store):
    assert [r.bill.ref for r in store.kitchen_open()] == [b.ref for b in BILLS]


def test_two_tablets_tapping_together_end_on_the_furthest_step(store):
    ref = BILLS[0].ref
    steps = ["ready", "preparing"] * 20
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda s: store.set_kitchen_status(ref, s), steps))
    assert store.get(ref).kitchen_status == "ready"


def test_kitchen_progress_and_sync_progress_are_separate(store):
    ref = BILLS[0].ref
    store.set_kitchen_status(ref, "done")
    assert store.get(ref).sync_state == "waiting"
    store.mark_sent(ref, order_id=5)
    assert store.get(ref).kitchen_status == "done"


def test_oldest_waiting_is_the_earliest_unsent_bill(store):
    assert store.oldest_waiting() == BILLS[0].placed_at
    for b in BILLS:
        store.mark_sent(b.ref, order_id=1)
    assert store.oldest_waiting() is None


def test_cleanup_deletes_only_old_sent_bills_the_kitchen_finished(store):
    from datetime import UTC, datetime, timedelta

    sent_done, sent_cooking, waiting, rejected = BILLS[0].ref, BILLS[1].ref, BILLS[2].ref, BILLS[3].ref
    store.mark_sent(sent_done, order_id=1)
    store.set_kitchen_status(sent_done, "done")
    store.mark_sent(sent_cooking, order_id=2)
    store.set_kitchen_status(waiting, "done")
    store.mark_rejected(rejected, "no")
    store.set_kitchen_status(rejected, "done")
    # Nothing is old enough yet.
    assert store.purge_sent(datetime.now(UTC) - timedelta(days=1)) == 0
    # From the future, only the sent and finished bill goes.
    assert store.purge_sent(datetime.now(UTC) + timedelta(seconds=5)) == 1
    assert store.get(sent_done) is None
    for ref in (sent_cooking, waiting, rejected):
        assert store.get(ref) is not None


def test_the_catalogue_copy_is_kept_as_sent_and_replaced_whole(store):
    from datetime import UTC, datetime

    assert store.load_catalog("menu") is None
    first = {"items": [{"id": 1, "name": "Masala Chai"}], "variants": {}}
    when = datetime.now(UTC)
    store.save_catalog("menu", first, when)
    body, fetched = store.load_catalog("menu")
    assert body == first and fetched == when
    store.save_catalog("menu", {"items": []}, when)
    assert store.load_catalog("menu")[0] == {"items": []}
