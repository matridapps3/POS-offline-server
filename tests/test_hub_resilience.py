"""The hub's handback when things go wrong: a lost answer, a change made while
an order was on its way, a counter lost to a reinstall, an order live will not
take, Wi-Fi tills reading the status, and the owner's way out of a clash.
Each case was found by an audit and is kept fixed here.
"""

import json
import threading
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from offline_server.app import create_app
from offline_server.config import Settings, origin_of
from offline_server.db import open_db
from offline_server.hub.cafe import scheduled_menu
from offline_server.hub.store import HubStore, fingerprint, rebase
from offline_server.store import MemoryBillStore


def fresh_store(tmp_path) -> HubStore:
    conn = open_db(str(tmp_path / "hub.db"), "k" * 32)
    return HubStore(conn, threading.Lock())


def line(i, name="Tea", qty=1, each=1000, new=True):
    out = {"id": i, "name_snapshot": name, "qty": qty, "unit_price_paise": each, "line_total_paise": qty * each}
    if new:
        out["hub_new"] = True
    return out


def hub_order(oid=900000001, paid=False, lines=None):
    lines = lines or [line(950000001)]
    total = sum(x["line_total_paise"] for x in lines)
    return {
        "id": oid, "code": "H1", "day_key": "2026-12-03", "offline_ref": "HUB-1", "table_id": None,
        "status": "closed" if paid else "placed", "payment_status": "paid" if paid else "unpaid",
        "total_paise": total, "amount_paid_paise": total if paid else 0, "lines": lines,
        "invoice_no": "CTC/26-27/HUB-00001", "hub_base_paid": 0,
        "hub_payments": [{"method": "cash", "amount_paise": total}] if paid else [],
        "hub_voids": [], "hub_log": [{"action": "order.place"}] + ([{"action": "order.pay"}] if paid else []),
    }


def live_copy(live_id=55, paid=False, line_id=7001):
    o = hub_order(paid=paid)
    o.update({"id": live_id, "lines": [{**line(line_id, new=False), "order_id": live_id}]})
    for k in ("hub_payments", "hub_voids", "hub_log", "hub_base_paid"):
        o.pop(k)
    return o


# ------------------------------------------------------------------ lost answers


def test_paid_while_its_send_was_answered_late_keeps_the_payment(tmp_path):
    """The audit's worst case: sent unpaid, paid at the hub before live's
    answer arrives. The payment must go to live as a change, not vanish."""
    store = fresh_store(tmp_path)
    store.save_order(hub_order(), origin="hub", ref="HUB-1")
    row = store.waiting_orders(5)[0]
    sent = json.loads(row["body"])
    store.record_attempt(row["id"], sent)
    store.save_order(hub_order(paid=True))  # staff take the money meanwhile
    store.mark_order_sent(row["id"], row["changed_at"], live_copy(), sent)

    assert store.order_row(900000001) is None
    moved = store.order_row(55)
    assert moved["origin"] == "live" and moved["sync_state"] == "waiting"
    assert moved["base"] == fingerprint(live_copy())
    body = json.loads(moved["body"])
    assert body["payment_status"] == "paid"
    assert body["hub_payments"] == [{"method": "cash", "amount_paise": 1000}], "only the new payment goes"
    assert body["hub_log"] == [{"action": "order.pay"}], "the order is not logged as placed twice"
    assert body["lines"][0]["id"] == 7001 and "hub_new" not in body["lines"][0], "the line is not added twice"
    assert store.get_meta("moved:900000001") == 55


def test_answer_lost_then_changed_then_resent_live_answers_with_the_first(tmp_path):
    """Sent once (answer lost), paid, sent again: live says "already have it"
    and hands back the first version. The hub works out the payment."""
    store = fresh_store(tmp_path)
    store.save_order(hub_order(), origin="hub", ref="HUB-1")
    first = store.waiting_orders(5)[0]
    store.record_attempt(first["id"], json.loads(first["body"]))  # answer lost
    store.save_order(hub_order(paid=True))
    second = store.waiting_orders(5)[0]
    store.record_attempt(second["id"], json.loads(second["body"]))
    store.mark_order_sent(second["id"], second["changed_at"], live_copy(), json.loads(second["body"]))
    body = json.loads(store.order_row(55)["body"])
    assert body["payment_status"] == "paid"
    assert len(body["hub_payments"]) == 1
    assert store.order_row(55)["sync_state"] == "waiting"


def test_a_clean_send_still_takes_lives_copy(tmp_path):
    store = fresh_store(tmp_path)
    store.save_order(hub_order(paid=True), origin="hub", ref="HUB-1")
    row = store.waiting_orders(5)[0]
    store.record_attempt(row["id"], json.loads(row["body"]))
    store.mark_order_sent(row["id"], row["changed_at"], live_copy(paid=True), json.loads(row["body"]))
    moved = store.order_row(55)
    assert moved["sync_state"] == "clean" and moved["dirty"] == 0


def test_rebase_maps_only_lines_live_added(tmp_path):
    attempt = {"lines": [[7001, False], [950000002, True]], "n_pay": 1, "n_void": 0, "n_log": 0}
    body = {"id": 55, "lines": [line(7001, new=False), line(950000002, "Cake"), line(950000003, "Bun")],
            "hub_payments": [{"amount_paise": 1}, {"amount_paise": 2}], "hub_voids": [], "hub_log": []}
    live = {"id": 55, "amount_paid_paise": 1, "lines": [line(7001, new=False), line(7005, "Cake", new=False)]}
    out = rebase(body, attempt, live)
    assert [x["id"] for x in out["lines"]] == [7001, 7005, 950000003]
    assert out["lines"][2]["hub_new"] is True
    assert out["hub_payments"] == [{"amount_paise": 2}]
    assert out["hub_base_paid"] == 1
    assert rebase(body, {**attempt, "lines": [[950000002, True], [950000009, True]]}, live) is None


# ------------------------------------------------------------------ counters


def test_references_carry_on_after_a_reinstall(tmp_path):
    store = fresh_store(tmp_path)
    store.set_meta("state:hub_ref_last", 41)
    assert store.next_ref_seq() == 42
    assert store.next_ref_seq() == 43


def test_order_codes_carry_on_after_a_mid_day_reinstall(tmp_path):
    from offline_server.hub.cafe import next_code

    store = fresh_store(tmp_path)
    store.set_meta("state:hub_code_last", {"day_key": "2026-12-03", "seq": 7})
    assert next_code(store, "2026-12-03") == "H8"
    assert next_code(store, "2026-12-04") == "H1"


def test_a_clashed_live_order_can_be_put_back_but_a_hub_order_cannot(tmp_path):
    store = fresh_store(tmp_path)
    store.save_order(hub_order(), origin="hub", ref="HUB-1")
    store.mark_order_problem(900000001, "rejected", "no")
    assert store.discard_order(900000001) is False, "made at the hub: it exists nowhere else"
    store.mirror_orders([live_copy()])
    store.save_order({**live_copy(), "status": "accepted"})
    store.set_meta("conflict_live:55", {**live_copy(), "status": "ready"})
    store.mark_order_problem(55, "conflict", "changed on live")
    assert store.retry_order(55) is True
    assert store.order_row(55)["base"] == fingerprint({**live_copy(), "status": "ready"}), "goes on top of live's copy"
    store.mark_order_problem(55, "conflict", "again")
    assert store.discard_order(55) is True
    assert store.order_row(55) is None


def test_changed_fields_name_only_what_the_hub_changed(tmp_path):
    store = fresh_store(tmp_path)
    store.mirror_orders([{**live_copy(), "staff_note": None}])
    store.save_order({**live_copy(), "status": "accepted", "staff_note": None})
    assert store.change_entry_fields(55, {**live_copy(), "status": "accepted", "staff_note": None}) == ["status"]


# ------------------------------------------------------------------ menu windows


def test_menu_follows_lives_window_schedule():
    menu = {
        "items": [{"id": 1, "available": True, "variants": [{"id": 10, "available": True}]}],
        "variants": {"10": {"id": 10, "available": True}},
        "combos": {"5": {"id": 5, "available": True, "groups": [{"options": [{"variant_id": 10, "available": True}]}]}},
    }
    now = datetime.now(UTC)
    schedule = [
        {"at": (now - timedelta(minutes=5)).isoformat(), "items": [], "variants": [], "combos": []},
        {"at": (now + timedelta(hours=2)).isoformat(), "items": [1], "variants": [10], "combos": [5]},
    ]
    out = scheduled_menu(menu, schedule, now)
    assert out["variants"]["10"]["available"] is False
    assert out["items"][0]["available"] is False and out["items"][0]["variants"][0]["available"] is False
    assert out["combos"]["5"]["available"] is False
    assert out["combos"]["5"]["groups"][0]["options"][0]["available"] is False
    assert scheduled_menu(menu, schedule, now + timedelta(hours=3))["variants"]["10"]["available"] is True
    assert scheduled_menu(menu, [], now) is menu


# ------------------------------------------------------------------ settings


def test_pos_address_with_a_path_is_cut_to_its_origin():
    assert origin_of("https://pos-chaitechugli.up.railway.app/#orders") == "https://pos-chaitechugli.up.railway.app"
    assert origin_of("pos.example.com/billing") == "https://pos.example.com"
    assert origin_of("http://localhost:5180/") == "http://localhost:5180"
    s = Settings(_env_file=None, cors_origins="https://a.example.com/#x, https://a.example.com")
    assert s.cors_origin_list == ["https://a.example.com"]


# ------------------------------------------------------------------ the status page


def _app(tmp_path, lan_password="tablet-pass"):
    cfg = Settings(_env_file=None, lan_password=lan_password, main_server_url="", pos_dir="",
                   db_path=str(tmp_path / "s.db"))
    return create_app(cfg, store=MemoryBillStore())


def test_tablets_on_the_wifi_can_read_the_status(tmp_path):
    app = _app(tmp_path)
    with TestClient(app, client=("192.168.1.50", 50000), base_url="http://192.168.1.10:8765") as c:
        assert c.get("/status").status_code == 200
        assert c.post("/status/rejected/x/retry").status_code in (401, 403), "the rest stays behind the password"


def test_stuck_order_buttons_need_the_owner_or_a_manager(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as c:
        hub = app.state.hub_store
        if hub is None:
            return  # a server without the cafe hub has no such buttons
        hub.remember_session("counter-token", {"id": 2, "name": "C", "role": "counter"}, "live")
        hub.remember_session("owner-token", {"id": 1, "name": "O", "role": "owner"}, "live")
        hub.save_order(hub_order(), origin="hub", ref="HUB-1")
        hub.mark_order_problem(900000001, "rejected", "no")
        assert c.post("/status/orders/900000001/retry").status_code == 403
        assert c.post("/status/orders/900000001/retry", headers={"authorization": "Bearer counter-token"}).status_code == 403
        r = c.post("/status/orders/900000001/retry", headers={"authorization": "Bearer owner-token"})
        assert r.status_code == 200 and hub.order_row(900000001)["sync_state"] == "waiting"
        assert c.post("/status/orders/900000001/use-live", headers={"authorization": "Bearer owner-token"}).status_code == 409


def test_old_signins_and_riders_do_not_open_the_hub(tmp_path):
    store = fresh_store(tmp_path)
    store.remember_session("rider-token", {"id": 9, "name": "R", "role": "rider"}, "live")
    assert store.session("rider-token") is None
    store.remember_session("old-token", {"id": 2, "name": "C", "role": "counter"}, "live")
    with store._lock:
        store._db.execute("UPDATE hub_sessions SET seen_at = ? WHERE source = 'live'",
                          ((datetime.now(UTC) - timedelta(days=31)).isoformat().replace("+00:00", "Z"),))
    assert store.session("old-token") is None
