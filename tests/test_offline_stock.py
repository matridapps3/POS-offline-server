"""Counted items during an outage. Live refuses an order once a counted item
runs short (orders.js, takeStock); the hub now does the same from the counts
in its copy, less what it sold and has not handed back, instead of
overselling until the bills reach live. Anything unexpected lets the order
through, so billing never stops over it.
"""

import threading

import offline_server.app  # noqa: F401  (loads the hub modules in their usual order)
from offline_server.db import open_db
from offline_server.hub.cafe import Copy, stock_left, stock_menu, stock_short
from offline_server.hub.store import HubStore

MENU = {
    "items": [
        {"id": 1, "name": "Brownie", "available": True, "variants": [{"id": 11, "item_id": 1, "available": True}]},
        {"id": 2, "name": "Chai", "available": True, "variants": [{"id": 21, "item_id": 2, "available": True}]},
    ],
    "variants": {
        "11": {"id": 11, "item_id": 1, "available": True},
        "21": {"id": 21, "item_id": 2, "available": True},
    },
    "combos": {
        "5": {"id": 5, "available": True, "groups": [{"options": [{"variant_id": 11, "available": True}]}]},
        "6": {"id": 6, "available": True, "groups": []},
    },
}


def fresh(tmp_path, stock=None) -> HubStore:
    store = HubStore(open_db(str(tmp_path / "hub.db"), "k" * 32), threading.Lock())
    store.set_meta("state:menu", MENU)
    if stock is not None:
        store.set_meta("state:stock", stock)
    return store


def sold(store, oid, lines, status="placed"):
    store.save_order({"id": oid, "status": status, "day_key": "2026-12-04", "lines": lines}, origin="hub", ref=f"HUB-{oid}")


def test_nothing_counted_changes_nothing(tmp_path):
    store = fresh(tmp_path)
    assert stock_left(store, MENU) is None
    assert stock_short(store, MENU, [{"variant_id": 11, "qty": 50}]) == []
    assert Copy(store).menu["variants"]["11"]["available"] is True


def test_an_order_beyond_the_count_is_refused_in_live_words(tmp_path):
    store = fresh(tmp_path, {"counted": {"1": 3}, "combo_items": {}})
    assert stock_short(store, MENU, [{"variant_id": 11, "qty": 3}]) == []
    assert stock_short(store, MENU, [{"variant_id": 11, "qty": 4}]) == ["Brownie (only 3 left)"]
    assert stock_short(store, MENU, [{"variant_id": 21, "qty": 40}]) == [], "an item not counted is never limited"


def test_what_the_hub_sold_and_has_not_handed_back_counts(tmp_path):
    store = fresh(tmp_path, {"counted": {"1": 3}, "combo_items": {}})
    sold(store, 900000001, [{"id": 1, "hub_new": True, "variant_id": 11, "qty": 2}])
    assert stock_left(store, MENU) == {1: 1}
    assert stock_short(store, MENU, [{"variant_id": 11, "qty": 2}]) == ["Brownie (only 1 left)"]
    sold(store, 900000002, [{"id": 2, "hub_new": True, "variant_id": 11, "qty": 1}])
    assert stock_short(store, MENU, [{"variant_id": 11, "qty": 1}]) == ["Brownie (sold out)"]
    copy = Copy(store)
    assert copy.menu["variants"]["11"]["available"] is False, "the menu shows it sold out"
    assert copy.menu["items"][0]["available"] is False
    assert copy.menu["variants"]["21"]["available"] is True, "the rest of the menu is untouched"


def test_lines_already_on_live_and_cancelled_orders_do_not_count(tmp_path):
    store = fresh(tmp_path, {"counted": {"1": 2}, "combo_items": {}})
    # A live order: its old line is already in live's count; only the line
    # added at the hub counts.
    sold(store, 41, [{"id": 7, "variant_id": 11, "qty": 1}, {"id": 8, "hub_new": True, "variant_id": 11, "qty": 1}])
    sold(store, 900000003, [{"id": 3, "hub_new": True, "variant_id": 11, "qty": 5}], status="cancelled")
    assert stock_left(store, MENU) == {1: 1}


def test_handed_back_orders_no_longer_count(tmp_path):
    store = fresh(tmp_path, {"counted": {"1": 2}, "combo_items": {}})
    sold(store, 900000004, [{"id": 4, "hub_new": True, "variant_id": 11, "qty": 2}])
    assert stock_left(store, MENU) == {1: 0}
    store.mark_order_sent(900000004, store.order_row(900000004)["changed_at"], None)
    assert stock_left(store, MENU) == {1: 2}, "live's next count already has them"


def test_combos_take_their_counted_parts_and_picks(tmp_path):
    store = fresh(tmp_path, {"counted": {"1": 3}, "combo_items": {"6": [[1, 2]]}})
    assert stock_short(store, MENU, [{"combo_id": 6, "qty": 1}]) == []
    assert stock_short(store, MENU, [{"combo_id": 6, "qty": 2}]) == ["Brownie (only 3 left)"]
    assert stock_short(store, MENU, [{"combo_id": 5, "qty": 2, "choices": [{"variant_id": 11, "qty": 2}]}]) == [
        "Brownie (only 3 left)"
    ]
    sold(store, 900000005, [{"id": 5, "hub_new": True, "combo_id": 6, "qty": 1,
                             "parts": [{"variant_id": 11, "chosen": True, "each": 1}]}])
    assert stock_left(store, MENU) == {1: 0}


def test_a_combo_whose_counted_part_ran_out_shows_sold_out(tmp_path):
    out = stock_menu(MENU, {1: 0}, {"6": [[1, 1]]})
    assert out["combos"]["6"]["available"] is False
    assert out["combos"]["5"]["groups"][0]["options"][0]["available"] is False, "a pick of it is off too"
    assert MENU["combos"]["6"]["available"] is True, "the stored copy itself is not changed"


def test_a_broken_count_never_stops_billing(tmp_path):
    store = fresh(tmp_path, {"counted": {"1": "lots"}, "combo_items": {}})
    assert stock_left(store, MENU) is None
    assert stock_short(store, MENU, [{"variant_id": 11, "qty": 9}]) == []
    assert Copy(store).menu["variants"]["11"]["available"] is True
