"""The in-cafe POS calls, answered by the hub during an outage.

One function per call, in the order the POS uses them. Each names the live
code it follows; the shapes, rules and error words are live's, so the POS
cannot tell which one answered, beyond the strip that says the cafe is
running on the counter PC.
"""

import math
from datetime import UTC, datetime, timedelta

from .cafe import (
    DEVICE,
    NOT_STARTED,
    OPEN_STATUSES,
    STATION_KEYS,
    TRANSITIONS,
    Copy,
    amount_paid_by_method,
    as_int,
    by_placed,
    detect_gst,
    ist_day_key,
    kitchen_gate,
    load,
    log,
    next_code,
    next_id,
    next_invoice,
    offer_discounts,
    paid_so_far,
    parse_iso,
    plan_line,
    price,
    public,
    resolve_for_discounts,
    rupees,
    save,
    stations_needed,
    stock_short,
    sync_payment,
    tax_for,
    touch,
    utc,
)
from .engine import Context, Refused, need, route
from .pricing import PricingError, js_round, price_cart
from .routes_auth import approver_for, owner_approval
from .store import now_iso

NEEDS_INTERNET = "This needs the internet. It works again as soon as the connection is back."
PAY_METHODS_OFFLINE = ("cash", "upi_counter")


def _all(ctx: Context) -> list[dict]:
    return ctx.store.orders()


# ------------------------------------------------------------------ catalog


@route("GET", "/api/menu")
def menu(ctx: Context):
    copy = Copy(ctx.store)
    copy.require()
    out = dict(copy.menu)
    out.setdefault("offer", None)
    out["delivery"] = {"enabled": False, "fee_paise": 0, "free_above_paise": 0, "min_order_paise": 0,
                       "cod_enabled": False, "cod_max_paise": 0}
    return 200, out


@route("GET", "/api/tables")
def tables(ctx: Context):
    need(ctx)
    copy = Copy(ctx.store)
    busy: dict = {}
    for o in _all(ctx):
        if o.get("table_id") is not None and o.get("status") in OPEN_STATUSES:
            b = busy.setdefault(o["table_id"], {"n": 0, "since": None})
            b["n"] += 1
            if b["since"] is None or str(o.get("placed_at")) < b["since"]:
                b["since"] = str(o.get("placed_at"))
    out = []
    for t in sorted(copy.tables, key=lambda t: t.get("number") or 0):
        b = busy.get(t["id"], {"n": 0, "since": None})
        out.append({**t, "qr_token": t.get("qr_token"), "open_orders": b["n"], "open_since": b["since"],
                    "held": None, "occupied": b["n"] > 0})
    return 200, {"tables": out}


@route("GET", "/api/settings/pos")
def pos_settings(ctx: Context):
    need(ctx)
    copy = Copy(ctx.store)
    if not copy.pos_settings:
        raise Refused(503, NEEDS_INTERNET)
    return 200, copy.pos_settings


@route("GET", "/api/staff/waiters")
def waiters(ctx: Context):
    need(ctx, "counter")
    return 200, {"waiters": Copy(ctx.store).waiters}


@route("POST", "/api/orders/upsell")
def upsell(ctx: Context):
    need(ctx, "counter")
    return 200, {"upsell": None}


@route("GET", "/api/payments/razorpay/enabled")
def razorpay_enabled(ctx: Context):
    return 200, {"enabled": False}


@route("GET", "/api/payments/upi/enabled")
def upi_enabled(ctx: Context):
    need(ctx, "counter")
    return 200, {"enabled": False}


@route("GET", "/api/printers/status")
def printers_status(ctx: Context):
    need(ctx)
    return 200, {"kitchen": False, "bill": False, "agent_online": False}


@route("POST", "/api/orders/{id}/print-kot")
def print_kot(ctx: Context):
    need(ctx, "counter", "kitchen")
    raise Refused(409, "No kitchen printer is set up", code="no_printer")


@route("POST", "/api/orders/{id}/print-bill")
def print_bill(ctx: Context):
    need(ctx, "counter")
    raise Refused(409, "No bill printer is set up", code="no_printer")


@route("POST", "/api/orders/{id}/reprint")
def reprint(ctx: Context):
    staff = need(ctx, "counter")
    order = load(ctx.store, ctx.params["id"], missing_status=404)
    via = ctx.body.get("via") or "print"
    if via not in ("print", "whatsapp", "sms"):
        raise Refused(400, "Print, WhatsApp or SMS")
    touch(order)
    log(order, staff, "bill.reprint" if via == "print" else "bill.share",
        f"Bill {order.get('invoice_no') or order.get('code')} {'reprinted' if via == 'print' else 'shared by ' + via}")
    save(ctx.store, order)
    return 200, {"ok": True, "invoice_no": order.get("invoice_no")}


# ------------------------------------------------------------------ order input


def _check_lines(raw) -> list[dict]:
    """The order body's lines, checked the way routes/orders.js's schema does."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 40:
        raise Refused(400, "Invalid order")
    out = []
    for line in raw:
        if not isinstance(line, dict):
            raise Refused(400, "Invalid order")
        v, c, q = as_int(line.get("variant_id")), as_int(line.get("combo_id")), as_int(line.get("qty"))
        if (v is None) == (c is None) or (v is not None and v <= 0) or (c is not None and c <= 0):
            raise Refused(400, "Invalid order")
        if q is None or not 1 <= q <= 50:
            raise Refused(400, "Invalid order")
        addon_ids = line.get("addon_ids") or []
        choices = line.get("choices") or []
        note = line.get("note")
        if not isinstance(addon_ids, list) or len(addon_ids) > 20 or not isinstance(choices, list) or len(choices) > 25:
            raise Refused(400, "Invalid order")
        if note is not None and (not isinstance(note, str) or len(note) > 300):
            raise Refused(400, "Invalid order")
        clean = {"qty": q}
        if v is not None:
            clean["variant_id"] = v
            if addon_ids:
                clean["addon_ids"] = addon_ids
        else:
            clean["combo_id"] = c
            if choices:
                clean["choices"] = choices
        if note:
            clean["note"] = note
        out.append(clean)
    return out


def _clean_note(text) -> str | None:
    import re

    s = re.sub(r"\s+", " ", str(text or "")).strip()[:300]
    return s or None


def _manual_line(ctx: Context, copy: Copy, cart: dict, manual: dict, *, over_limit: bool) -> dict:
    """manualDiscountLine (bill-actions.js:55-108)."""
    kind = manual.get("kind")
    value = manual.get("value")
    reason = str(manual.get("reason") or "").strip()
    if kind not in ("percent", "flat") or not isinstance(value, (int, float)) or isinstance(value, bool):
        raise Refused(400, "Invalid order")
    if value <= 0 or value > 10_000_000 or (kind == "percent" and value > 100) or (kind == "flat" and not float(value).is_integer()):
        raise Refused(400, "Invalid order")
    if not 2 <= len(reason) <= 120:
        raise Refused(400, "Invalid order")
    try:
        subtotal = price_cart(copy.menu, cart, {})["subtotal_paise"]
    except PricingError as err:
        raise Refused(
            409,
            str(err),
            unavailable=err.unavailable,
            unknown=err.unknown,
            unavailable_variants=err.unavailable_variants,
            unavailable_combos=err.unavailable_combos,
        ) from err
    amount = js_round(subtotal * float(value) / 100) if kind == "percent" else js_round(float(value))
    pct = 100.0 if over_limit else copy.max_discount_pct()
    ceiling = math.floor(subtotal * pct / 100)
    if amount <= 0:
        raise Refused(409, "The discount has to be more than nothing")
    if amount > ceiling:
        raise Refused(
            409,
            f"The most a bill can be discounted is {pct:g}%, which is {rupees(ceiling)} on this one"
            if pct > 0
            else "Discounts are switched off for this cafe",
        )
    limit = math.floor(subtotal * copy.max_discount_pct() / 100)
    return {"kind": "manual", "amount_paise": amount, "reference": reason[:120] or None, "over_limit": amount > limit}


def _owner_approval(ctx: Context, pin) -> dict | None:
    """ownerApproval: the owner signed in, or the owner's PIN."""
    return owner_approval(ctx, pin)


# ------------------------------------------------------------------ orders


@route("POST", "/api/orders/quote")
def quote(ctx: Context):
    copy = Copy(ctx.store)
    copy.require()
    if ctx.body.get("channel") != "counter":
        raise Refused(503, NEEDS_INTERNET)
    if not ctx.staff:
        raise Refused(403, "Counter prices need staff login")
    try:
        lines = _check_lines(ctx.body.get("lines"))
    except Refused:
        raise Refused(400, "Invalid cart") from None
    cart = {"lines": lines}
    table = None
    if isinstance(ctx.body.get("table_number"), int):
        table = copy.table_by_number(ctx.body["table_number"])
    table_id = table["id"] if table else None
    now = datetime.now(UTC)
    discounts: list[dict] = []
    manual = ctx.body.get("manual_discount")
    over = False
    if isinstance(manual, dict):
        try:
            line = _manual_line(ctx, copy, cart, manual, over_limit=manual.get("over_limit") is True)
            over = manual.get("over_limit") is True
            discounts.append({k: line[k] for k in ("kind", "amount_paise", "reference")})
        except Refused:
            pass
    discounts += offer_discounts(copy, resolve_for_discounts(copy.menu, lines), now)
    priced = price(copy, cart, discounts, table_id=table_id,
                   service_charge=ctx.body.get("service_charge") is not False, over_limit=over)
    return 200, {**priced, "delivery_fee_paise": 0, "delivery_below_min": False, "delivery_min_order_paise": 0,
                 "upsell": None, "cashback_earn_paise": 0}


@route("POST", "/api/orders")
def place(ctx: Context):
    copy = Copy(ctx.store)
    copy.require()
    staff = ctx.staff
    if ctx.body.get("channel") != "counter":
        raise Refused(503, NEEDS_INTERNET)
    if not staff:
        raise Refused(403, "Counter orders need staff login")
    if ctx.body.get("business"):
        raise Refused(503, "A GST bill to a business needs the internet. Bill it as an ordinary sale, or wait.")

    key = ctx.request.headers.get("idempotency-key") if ctx.request is not None else None
    if key:
        had = ctx.store.get_meta(f"idem:{key}")
        if had and ctx.store.order(int(had)):
            return 201, {"order": public(ctx.store.order(int(had)))}

    lines = _check_lines(ctx.body.get("lines"))
    cart = {"lines": lines}
    # Counted items stop at their count, as on live (takeStock).
    short = stock_short(ctx.store, copy.menu, lines)
    if short:
        raise Refused(409, f"Not enough stock: {', '.join(short)}")
    b = ctx.body
    table = None
    if b.get("table_number") is not None:
        n = as_int(b.get("table_number"))
        if n is None or not 1 <= n <= 999:
            raise Refused(400, "Invalid order")
        table = copy.table_by_number(n)
        if not table:
            raise Refused(400, "That table number is not valid")
    table_id = table["id"] if table else None
    customer_name = _clean_note(b.get("customer_name"))
    customer_name = customer_name[:60] if customer_name else None
    is_tab = False
    if b.get("pay_later"):
        if table:
            if not (copy.pos_settings.get("dinein_pay_at_end", True)):
                raise Refused(409, "Dine-in is set to pay when ordering. Take the payment now.")
        elif not customer_name:
            raise Refused(400, "A tab without a table needs a name to find it by")
        is_tab = True

    now = datetime.now(UTC)
    discounts: list[dict] = []
    over_limit_ok = False
    approved = None
    manual = b.get("manual_discount")
    if isinstance(manual, dict):
        line = _manual_line(ctx, copy, cart, manual, over_limit=True)
        if line["over_limit"]:
            approved = _owner_approval(ctx, manual.get("approver_pin"))
            if approved is None:
                _manual_line(ctx, copy, cart, manual, over_limit=False)
            over_limit_ok = True
        else:
            approved = approver_for(ctx, manual.get("approver_pin"))
        discounts.append({k: line[k] for k in ("kind", "amount_paise", "reference")})
    discounts += offer_discounts(copy, resolve_for_discounts(copy.menu, lines), now)
    priced = price(copy, cart, discounts, table_id=table_id,
                   service_charge=b.get("service_charge") is not False, over_limit=over_limit_ok)

    store = ctx.store
    order_id = next_id(store, "order")
    seq = store.next_ref_seq()
    day = ist_day_key(now)
    at = utc(now)
    rate, inclusive = copy.gst()
    order_lines = []
    for pl in priced["lines"]:
        station, parts = plan_line(copy, pl)
        order_lines.append(
            {
                "id": next_id(store, "line"),
                "order_id": order_id,
                "hub_new": True,
                "variant_id": pl["variant_id"],
                "combo_id": pl["combo_id"],
                "name_snapshot": pl["name_snapshot"],
                "unit_price_paise": pl["unit_price_paise"],
                "qty": pl["qty"],
                "line_total_paise": pl["line_total_paise"],
                "station": station,
                "parts": parts,
                "addons": pl["addons"],
                "note": pl["note"],
            }
        )
    order = {
        "id": order_id,
        "code": next_code(store, day),
        "day_key": day,
        "customer_id": None,
        "channel": "counter",
        "table_id": table_id,
        "status": "placed",
        "subtotal_paise": priced["subtotal_paise"],
        "discount_paise": priced["discount_paise"],
        "tax_paise": priced["tax_paise"],
        "total_paise": priced["total_paise"],
        "payment_status": "unpaid",
        "payment_method": None,
        "paid_at": None,
        "is_tab": 1 if is_tab else 0,
        "opened_by_staff_id": staff["id"] if is_tab else None,
        "delivery_address_id": None,
        "delivery_address_text": None,
        "delivery_fee_paise": 0,
        "packaging_paise": priced["packaging_paise"],
        "service_charge_paise": priced["service_charge_paise"],
        "offline_ref": f"{DEVICE}-{seq}",
        "delivered_at": None,
        "rider_id": None,
        "served_by_staff_id": None,
        "idempotency_key": key,
        "staff_note": _clean_note(b.get("staff_note") or b.get("order_note")),
        "cancel_reason": None,
        "ready_stations": [],
        "invoice_fy": None,
        "invoice_seq": None,
        "invoice_no": next_invoice(copy, store, now),
        "accepted_at": None,
        "ready_at": None,
        "buyer_name": None,
        "buyer_gstin": None,
        "buyer_address": None,
        "customer_name": customer_name,
        "placed_at": at,
        "closed_at": None,
        "lines": order_lines,
        "discounts": [
            {"id": next_id(store, "discount"), "order_id": order_id, **d} for d in priced["discounts"]
        ],
        "table_number": table["number"] if table else None,
        "customer_label": customer_name,
        "amount_paid_paise": 0,
        "amount_due_paise": priced["total_paise"],
        "business": None,
        "removed_items": [],
        "cod": False,
        "hub_gst": {"rate": rate, "inclusive": inclusive},
        "hub_base_paid": 0,
        "hub_payments": [],
        "hub_voids": [],
        "hub_log": [],
    }
    order["invoice_fy"] = order["invoice_no"].split("/")[1]
    if b.get("phone"):
        order["hub_phone"] = str(b["phone"])[:20]
    if approved and priced["discount_paise"]:
        manual_amount = next((d["amount_paise"] for d in priced["discounts"] if d["kind"] == "manual"), 0)
        log(order, staff, "order.discount", f"Discount of {rupees(manual_amount)} on order {order['code']}",
            amount=manual_amount, approved_by=approved.get("id"))
    store.save_order(order, origin="hub", ref=order["offline_ref"])
    if key:
        store.set_meta(f"idem:{key}", order_id)
    return 201, {"order": public(order)}


@route("GET", "/api/orders/active")
def active(ctx: Context):
    need(ctx, "counter", "kitchen")
    rows = [o for o in _all(ctx) if o.get("status") in OPEN_STATUSES and kitchen_gate(o)]
    return 200, {"orders": [public(o) for o in by_placed(rows)[:100]]}


@route("GET", "/api/orders/today")
def today(ctx: Context):
    need(ctx, "counter")
    day = ist_day_key()
    rows = [o for o in _all(ctx) if o.get("day_key") == day]
    return 200, {"orders": [public(o) for o in by_placed(rows)[:500]]}


@route("GET", "/api/orders/awaiting-payment")
def awaiting(ctx: Context):
    need(ctx, "counter")
    rows = [
        o
        for o in _all(ctx)
        if o.get("status") == "pending_payment"
        or (o.get("payment_status") == "part_paid" and o.get("status") not in ("closed", "cancelled"))
        or (o.get("payment_status") == "unpaid" and not int(o.get("is_tab") or 0) and o.get("status") in OPEN_STATUSES)
    ]
    return 200, {"orders": [public(o) for o in by_placed(rows)[:100]]}


@route("GET", "/api/orders/recent-done")
def recent_done(ctx: Context):
    need(ctx, "counter", "kitchen")
    now = datetime.now(UTC)
    out = []
    for o in _all(ctx):
        if o.get("status") not in ("ready", "out_for_delivery", "closed"):
            continue
        finished = parse_iso(o.get("ready_at") or o.get("closed_at"))
        if finished and now - timedelta(minutes=30) <= finished <= now + timedelta(seconds=60):
            out.append({**public(o), "finished_at": utc(finished)})
    out.sort(key=lambda o: o["finished_at"], reverse=True)
    return 200, {"orders": out[:40]}


@route("GET", "/api/orders/{id}")
def one(ctx: Context):
    if not ctx.staff:
        raise Refused(403, "Not your order")
    order = load(ctx.store, ctx.params["id"], missing_status=404)
    return 200, {"order": public(order)}


@route("GET", "/api/orders/{id}/upi.svg")
def upi_svg(ctx: Context):
    need(ctx, "counter")
    raise Refused(409, "The cafe's UPI ID is not set. Please pay at the counter.")


# ------------------------------------------------------------------ kitchen


def _kitchen_had(o: dict) -> bool:
    return o.get("status") in ("placed", "accepted", "preparing") and (
        o.get("payment_status") == "paid" or int(o.get("is_tab") or 0) == 1
    )


def _move(order: dict, to: str, *, reason: str | None = None) -> None:
    """transition (orders.js:1051-1135), on the hub's copy."""
    frm = order.get("status")
    legal = list(TRANSITIONS.get(frm, ()))
    if order.get("channel") == "app_delivery":
        if frm == "ready":
            legal.append("out_for_delivery")
        if frm == "out_for_delivery":
            legal += ["closed", "cancelled"]
    if to not in legal:
        raise Refused(409, f"Cannot go from {frm} to {to}")
    if to == "cancelled" and not str(reason or order.get("cancel_reason") or "").strip():
        raise Refused(409, "A cancellation needs a reason")
    if to == "closed" and int(order.get("is_tab") or 0) == 1 and int(order.get("amount_due_paise") or 0) > 0:
        raise Refused(409, "This table has not paid yet. Take the payment first.")
    at = now_iso()
    order["status"] = to
    if reason:
        order["cancel_reason"] = reason[:200]
    if to in ("closed", "cancelled"):
        order["closed_at"] = at
    if to == "accepted" and not order.get("accepted_at"):
        order["accepted_at"] = at
    if to == "ready" and not order.get("ready_at"):
        order["ready_at"] = at
    if to == "cancelled":
        order["hub_cancelled_from"] = frm
    if frm == "pending_payment" and to == "placed" and not order.get("invoice_no"):
        pass


@route("POST", "/api/orders/{id}/transition")
def transition(ctx: Context):
    staff = ctx.staff
    if not staff:
        raise Refused(401, "Login required")
    to = ctx.body.get("status")
    if to not in ("accepted", "preparing", "ready", "out_for_delivery", "closed", "cancelled"):
        raise Refused(400, "Invalid status")
    if staff.get("role") == "kitchen":
        if staff.get("station"):
            raise Refused(403, "This login can only mark its own station ready")
        if to not in ("accepted", "preparing", "ready"):
            raise Refused(403, "Kitchen cannot do that")
    reason = str(ctx.body.get("reason") or "").strip() or None
    approved = None
    if to == "cancelled" and reason:
        approved = approver_for(ctx, ctx.body.get("approver_pin"))
    order = touch(load(ctx.store, ctx.params["id"]))
    if to == "out_for_delivery":
        raise Refused(503, NEEDS_INTERNET)
    before = dict(order)
    _move(order, to, reason=reason)
    if to == "closed" and order.get("channel") != "app_delivery":
        if ctx.body.get("served_by"):
            order["served_by_staff_id"] = ctx.body["served_by"]
        elif order.get("table_id") is None and not order.get("served_by_staff_id"):
            order["served_by_staff_id"] = staff["id"]
    if to == "cancelled":
        paid = paid_so_far(order) > 0
        log(order, staff, "order.cancel",
            f"Cancelled order {order.get('code')}: {reason}" + (". It had been paid and was not refunded" if paid else ""),
            amount=order.get("total_paise"), approved_by=(approved or {}).get("id"))
    return 200, {"order": save(ctx.store, order), "was_in_kitchen": to == "cancelled" and _kitchen_had(before)}


@route("POST", "/api/orders/{id}/station-ready")
def station_ready(ctx: Context):
    staff = need(ctx, "kitchen", "counter")
    station = ctx.body.get("station")
    if not isinstance(station, str) or not 1 <= len(station) <= 20:
        raise Refused(400, "Which station?")
    if staff.get("role") == "kitchen" and staff.get("station") and staff["station"] != station:
        raise Refused(403, "This login can only mark its own station ready")
    if station not in STATION_KEYS:
        raise Refused(409, "Unknown kitchen station")
    order = touch(load(ctx.store, ctx.params["id"]))
    status = order.get("status")
    if status == "ready":
        raise Refused(409, "This order is already ready")
    if status not in ("placed", "accepted", "preparing"):
        raise Refused(409, f"The order is {status}, not in the kitchen")
    if not (order.get("payment_status") == "paid" or int(order.get("is_tab") or 0) == 1):
        raise Refused(409, "This order has not been paid for yet")
    needed, unassigned = stations_needed(order)
    if station not in needed and not unassigned:
        raise Refused(409, "This station has nothing to make for this order")
    ready = set(order.get("ready_stations") or []) | {station}
    order["ready_stations"] = [s for s in STATION_KEYS if s in ready]
    if needed <= ready and (not unassigned or ready):
        for step in ("accepted", "preparing", "ready"):
            if TRANSITIONS.get(order["status"]) and step in TRANSITIONS[order["status"]]:
                _move(order, step)
    return 200, {"order": save(ctx.store, order)}


@route("POST", "/api/orders/{id}/served-by")
def served_by(ctx: Context):
    need(ctx, "counter")
    waiter_id = ctx.body.get("served_by")
    order = load(ctx.store, ctx.params["id"], missing_status=404)
    if order.get("channel") == "app_delivery":
        raise Refused(400, "A delivery goes out with a rider, not a waiter")
    if order.get("status") in ("closed", "cancelled"):
        raise Refused(409, "This order is already finished")
    waiter = next((w for w in Copy(ctx.store).waiters if w.get("id") == waiter_id), None)
    if not waiter:
        raise Refused(400, "Pick a waiter from the list")
    touch(order)
    order["served_by_staff_id"] = waiter["id"]
    return 200, {"order": save(ctx.store, order), "waiter": {"id": waiter["id"], "name": waiter["name"]}}


# ------------------------------------------------------------------ payments


def _finish_if_stations_done(order: dict) -> None:
    """finishIfStationsDone (orders.js): every station still needed is ready."""
    if order.get("status") not in ("placed", "accepted", "preparing"):
        return
    ready = set(order.get("ready_stations") or [])
    if not ready or not order.get("lines"):
        return
    needed, _ = stations_needed(order)
    if not all(st in ready for st in needed):
        return
    for step in ("accepted", "preparing", "ready"):
        if TRANSITIONS.get(order["status"]) and step in TRANSITIONS[order["status"]]:
            _move(order, step)


def _ensure_invoice(ctx: Context, order: dict) -> None:
    """An order paid at the hub with no invoice number gets the hub's next one."""
    if order.get("invoice_no") or paid_so_far(order) <= 0:
        return
    order["invoice_no"] = next_invoice(Copy(ctx.store), ctx.store, datetime.now(UTC))
    order["invoice_fy"] = order["invoice_no"].split("/")[1]


def _take(order: dict, staff: dict, method: str, amount: int | None, reference=None) -> int:
    """recordPayment (orders.js:1285-1352) on the hub's copy. Answers the amount."""
    if order.get("payment_status") == "refunded":
        raise Refused(409, "Cannot take payment on a refunded order")
    if order.get("status") == "cancelled":
        raise Refused(409, "Cannot take payment on a cancelled order")
    due = max(0, int(order.get("total_paise") or 0) - paid_so_far(order))
    amt = due if amount is None else js_round(amount)
    if amt <= 0 and amount is not None:
        raise Refused(409, "The payment amount is not valid")
    if due <= 0:
        raise Refused(409, "Order is already paid")
    if amt <= 0:
        raise Refused(409, "The payment amount is not valid")
    if amt > due:
        raise Refused(409, f"Only ₹{js_round(due / 100)} is due")
    at = now_iso()
    order["hub_payments"].append({"method": method, "amount_paise": amt, "reference": reference,
                                  "staff_id": staff.get("id"), "created_at": at})
    order["payment_method"] = method
    sync_payment(order, at)
    if order["payment_status"] == "paid" and order.get("status") == "pending_payment":
        order["status"] = "placed"
    return amt


@route("POST", "/api/orders/{id}/pay")
def pay(ctx: Context):
    staff = need(ctx, "counter")
    method = ctx.body.get("method")
    amount = ctx.body.get("amount_paise")
    if method not in ("cash", "upi_counter", "online", "aggregator") or (
        amount is not None and (as_int(amount) is None or amount < 0)
    ):
        raise Refused(400, "Invalid payment")
    if method not in PAY_METHODS_OFFLINE:
        raise Refused(503, NEEDS_INTERNET)
    order = touch(load(ctx.store, ctx.params["id"]))
    _take(order, staff, method, amount, ctx.body.get("reference"))
    _ensure_invoice(ctx, order)
    return 200, {"order": save(ctx.store, order)}


@route("POST", "/api/orders/pay-split")
def pay_split(ctx: Context):
    staff = need(ctx, "counter")
    ids = ctx.body.get("order_ids")
    payments = ctx.body.get("payments")
    exact = bool(ctx.body.get("exact"))
    if (
        not isinstance(ids, list) or not 1 <= len(ids) <= 30 or any(as_int(i) is None or i <= 0 for i in ids)
        or not isinstance(payments, list) or not 1 <= len(payments) <= 12
        or any(
            not isinstance(p, dict) or p.get("method") not in PAY_METHODS_OFFLINE
            or as_int(p.get("amount_paise")) is None or not 1 <= p["amount_paise"] <= 10_000_000
            for p in payments
        )
    ):
        raise Refused(400, "Invalid split payment")
    ids = list(dict.fromkeys(int(i) for i in ids))
    orders = [touch(load(ctx.store, i, missing_status=404)) for i in ids]
    for o in orders:
        if o.get("status") == "cancelled":
            raise Refused(409, f"{o.get('code')} is cancelled")
        if o.get("payment_status") == "refunded":
            raise Refused(409, f"{o.get('code')} has been refunded")
    owed = sum(max(0, int(o["total_paise"]) - paid_so_far(o)) for o in orders)
    paying = sum(int(p["amount_paise"]) for p in payments)
    if owed <= 0:
        raise Refused(409, "This bill is already paid")
    if paying > owed:
        raise Refused(409, f"That is {rupees(paying - owed)} more than the {rupees(owed)} owed")
    if exact and paying != owed:
        raise Refused(409, f"The payments must add up to {rupees(owed)}. They come to {rupees(paying)}.")
    taken = []
    for p in payments:
        left = int(p["amount_paise"])
        for o in orders:
            if left <= 0:
                break
            due = max(0, int(o["total_paise"]) - paid_so_far(o))
            if due <= 0:
                continue
            chunk = min(due, left)
            _take(o, staff, p["method"], chunk, p.get("reference"))
            taken.append({"order_id": o["id"], "method": p["method"], "amount_paise": chunk})
            left -= chunk
    for o in orders:
        _ensure_invoice(ctx, o)
    saved = [save(ctx.store, o) for o in orders]
    return 200, {"orders": saved, "paid_paise": paying, "due_paise": sum(o["amount_due_paise"] for o in saved),
                 "taken": taken}


# ------------------------------------------------------------------ bill actions


def _refund_preview(order: dict) -> dict:
    by_method = amount_paid_by_method(order)
    refundable = order.get("payment_status") in ("paid", "part_paid")
    return {
        "order": {k: order.get(k) for k in ("id", "code", "invoice_no", "status", "payment_status", "total_paise")},
        "refundable": refundable,
        "blocked": "This order has already been refunded" if order.get("payment_status") == "refunded"
        else (None if refundable else "Nothing has been paid on this order"),
        "taken_paise": paid_so_far(order),
        "by_method": [{"method": m, "paise": p} for m, p in by_method.items() if p > 0],
        "points": 0,
        "stamps": 0,
        "cancels": order.get("status") in ("pending_payment", "placed", "accepted", "preparing", "ready", "out_for_delivery"),
    }


def _offline_money_only(by_method) -> None:
    for entry in by_method:
        if entry["method"] not in PAY_METHODS_OFFLINE and entry["paise"] > 0:
            raise Refused(503, "Money paid online goes back once the internet is back. Refund it then.")


@route("GET", "/api/orders/{id}/refund-preview")
def refund_preview(ctx: Context):
    need(ctx, "counter")
    order = load(ctx.store, ctx.params["id"], missing_status=404)
    return 200, {"preview": _refund_preview(order)}


@route("POST", "/api/orders/{id}/refund")
def refund(ctx: Context):
    staff = need(ctx, "counter")
    reason = str(ctx.body.get("reason") or "").strip()
    if not 3 <= len(reason) <= 200:
        raise Refused(400, "Say why the money is going back")
    order = touch(load(ctx.store, ctx.params["id"], missing_status=404))
    preview = _refund_preview(order)
    if not preview["refundable"]:
        raise Refused(409, preview["blocked"])
    approved = approver_for(ctx, ctx.body.get("approver_pin"))
    _offline_money_only(preview["by_method"])
    before = dict(order)
    at = now_iso()
    refunded = 0
    for entry in preview["by_method"]:
        order["hub_payments"].append({"method": entry["method"], "amount_paise": -entry["paise"],
                                      "reference": f"refund: {reason}"[:120], "staff_id": staff.get("id"),
                                      "created_at": at})
        refunded += entry["paise"]
    order["payment_status"] = "refunded"
    sync_payment(order, at)
    if order.get("status") in ("pending_payment", "placed", "accepted", "preparing", "ready", "out_for_delivery"):
        order["status"] = "cancelled"
        order["cancel_reason"] = f"Refunded: {reason}"[:200]
        order["closed_at"] = at
        order["hub_cancelled_from"] = before.get("status")
    log(order, staff, "order.refund", f"Refunded {rupees(refunded)} on order {order.get('code')}: {reason}",
        amount=refunded, approved_by=approved.get("id"))
    return 200, {
        "order": save(ctx.store, order),
        "refunded_paise": refunded,
        "by_method": preview["by_method"],
        "approved_by": approved,
        "razorpay_refunds": [],
        "was_in_kitchen": _kitchen_had(before),
    }


def _removal_plan(order: dict, items) -> dict:
    """removalPlan and rescaleBill (item-voids.js:62-246) on the hub's copy."""
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        raise Refused(400, "Pick the items to take off")
    if order.get("status") == "cancelled":
        raise Refused(409, "This order is cancelled")
    if order.get("payment_status") == "refunded":
        raise Refused(409, "This order has been refunded")
    if order.get("status") == "pending_payment":
        raise Refused(409, "This order has not been paid for. Cancel it instead.")
    lines = {line["id"]: line for line in order.get("lines") or []}
    wanted: dict[int, int] = {}
    for it in items:
        lid, qty = as_int((it or {}).get("line_id")), as_int((it or {}).get("qty"))
        if lid is None or qty is None or not 1 <= qty <= 999:
            raise Refused(400, "Pick the items to take off")
        wanted[lid] = wanted.get(lid, 0) + qty
    removed = []
    removed_paise = 0
    for lid, qty in wanted.items():
        line = lines.get(lid)
        if not line:
            raise Refused(409, "That item is not on this order")
        if qty > int(line["qty"]):
            raise Refused(409, f"Only {line['qty']} of {line['name_snapshot']} on this order")
        amount = int(line["line_total_paise"]) if qty == int(line["qty"]) else js_round(int(line["line_total_paise"]) * qty / int(line["qty"]))
        removed.append({"line_id": lid, "name": line["name_snapshot"], "qty": qty, "amount_paise": amount})
        removed_paise += amount
    left = sum(int(line["qty"]) for line in lines.values()) - sum(r["qty"] for r in removed)
    if left <= 0:
        raise Refused(409, "Refund the whole bill instead" if paid_so_far(order) > 0 else "Cancel the order instead")

    old_sub = int(order["subtotal_paise"])
    old_disc = int(order.get("discount_paise") or 0)
    packaging = int(order.get("packaging_paise") or 0)
    old_service = int(order.get("service_charge_paise") or 0)
    fee = int(order.get("delivery_fee_paise") or 0)
    old_tax = int(order.get("tax_paise") or 0)
    old_food = old_sub - old_disc
    old_taxable = old_food + packaging + old_service
    inclusive = int(order.get("total_paise") or 0) - fee == old_taxable
    new_sub = max(0, old_sub - removed_paise)
    ratio = new_sub / old_sub if old_sub > 0 else 0
    rows = [{**d, "amount_paise": js_round(int(d.get("amount_paise") or 0) * ratio)} for d in order.get("discounts") or []]
    new_disc = sum(d["amount_paise"] for d in rows) if rows else js_round(old_disc * ratio)
    while new_disc > new_sub and rows:
        big = max(rows, key=lambda d: d["amount_paise"])
        cut = min(big["amount_paise"], new_disc - new_sub)
        big["amount_paise"] -= cut
        new_disc -= cut
    new_food = new_sub - new_disc
    new_service = js_round(old_service * new_food / old_food) if old_food > 0 else 0
    new_taxable = new_food + packaging + new_service
    from .cafe import KNOWN_RATES

    rate = next((r for r in KNOWN_RATES if tax_for(old_taxable, r, inclusive) == old_tax), None)
    if rate is not None:
        new_tax = tax_for(new_taxable, rate, inclusive)
    else:
        new_tax = js_round(old_tax * new_taxable / old_taxable) if old_taxable > 0 else 0
    total = (new_taxable if inclusive else new_taxable + new_tax) + fee
    paid = paid_so_far(order)
    refund_paise = max(0, paid - total)
    by_method = []
    owed_back = refund_paise
    methods = amount_paid_by_method(order)
    for m in ("cash", "upi_counter", "online", "aggregator", "wallet"):
        if owed_back <= 0:
            break
        have = methods.get(m, 0)
        if have > 0:
            take = min(have, owed_back)
            by_method.append({"method": m, "paise": take})
            owed_back -= take
    return {
        "order": {k: order.get(k) for k in ("id", "code", "invoice_no", "status", "payment_status")},
        "removed": removed,
        "before": {"subtotal_paise": old_sub, "discount_paise": old_disc, "tax_paise": old_tax,
                   "total_paise": int(order["total_paise"])},
        "after": {"subtotal_paise": new_sub, "discount_paise": new_disc, "tax_paise": new_tax, "total_paise": total},
        "paid_paise": paid,
        "refund_paise": refund_paise,
        "by_method": by_method,
        "due_paise": max(0, total - min(paid, total)),
        "in_kitchen": order.get("status") in ("placed", "accepted", "preparing")
        and (order.get("payment_status") == "paid" or int(order.get("is_tab") or 0) == 1),
        "kitchen_started": order.get("status") not in ("placed", "accepted"),
        "_rows": rows,
        "_service": new_service,
    }


def _screen(plan: dict) -> dict:
    return {k: v for k, v in plan.items() if not k.startswith("_")}


@route("POST", "/api/orders/{id}/remove-items/preview")
def remove_preview(ctx: Context):
    need(ctx, "counter")
    order = load(ctx.store, ctx.params["id"], missing_status=404)
    return 200, {"preview": _screen(_removal_plan(order, ctx.body.get("items")))}


@route("POST", "/api/orders/{id}/remove-items")
def remove_items(ctx: Context):
    staff = need(ctx, "counter")
    reason = str(ctx.body.get("reason") or "").strip()
    if not 3 <= len(reason) <= 200:
        raise Refused(400, "Say why the items are coming off")
    order = touch(load(ctx.store, ctx.params["id"], missing_status=404))
    plan = _removal_plan(order, ctx.body.get("items"))
    approved = approver_for(ctx, ctx.body.get("approver_pin"))
    _offline_money_only(plan["by_method"])
    at = now_iso()
    by_id = {line["id"]: line for line in order["lines"]}
    removed_lines = []
    for r in plan["removed"]:
        line = by_id[r["line_id"]]
        removed_lines.append({k: line.get(k) for k in ("id", "name_snapshot", "station", "parts", "addons", "note")} | {"qty": r["qty"]})
        order["hub_voids"].append(
            {"line_id": line["id"], "variant_id": line.get("variant_id"), "combo_id": line.get("combo_id"),
             "name_snapshot": line["name_snapshot"], "qty": r["qty"], "amount_paise": r["amount_paise"],
             "station": line.get("station"), "parts": line.get("parts"), "addons": line.get("addons"),
             "note": line.get("note"), "reason": reason, "kitchen_started": plan["kitchen_started"],
             "staff_id": staff.get("id"), "approved_by": approved.get("id"), "at": at}
        )
        order.setdefault("removed_items", []).append(
            {"id": None, "line_id": line["id"], "name_snapshot": line["name_snapshot"], "qty": r["qty"],
             "amount_paise": r["amount_paise"], "station": line.get("station"), "parts": line.get("parts"),
             "reason": reason, "kitchen_started": plan["kitchen_started"], "at": at}
        )
        if r["qty"] == int(line["qty"]):
            order["lines"] = [x for x in order["lines"] if x["id"] != line["id"]]
        else:
            new_qty = int(line["qty"]) - r["qty"]
            if line.get("parts"):
                line["parts"] = [{**p, "qty": max(1, round(int(p["qty"]) * new_qty / int(line["qty"])))} for p in line["parts"]]
            line["line_total_paise"] = int(line["unit_price_paise"]) * new_qty
            line["qty"] = new_qty
    after = plan["after"]
    order["subtotal_paise"] = sum(int(x["line_total_paise"]) for x in order["lines"])
    order["discounts"] = plan["_rows"]
    order["discount_paise"] = sum(int(d["amount_paise"]) for d in order["discounts"])
    order["service_charge_paise"] = plan["_service"]
    order["hub_gst"] = order.get("hub_gst") or detect_gst(order)
    food = order["subtotal_paise"] - order["discount_paise"]
    taxable = food + int(order.get("packaging_paise") or 0) + order["service_charge_paise"]
    order["tax_paise"] = tax_for(taxable, order["hub_gst"]["rate"], order["hub_gst"]["inclusive"])
    order["total_paise"] = (taxable if order["hub_gst"]["inclusive"] else taxable + order["tax_paise"]) + int(order.get("delivery_fee_paise") or 0)
    _ = after
    for entry in plan["by_method"]:
        order["hub_payments"].append({"method": entry["method"], "amount_paise": -entry["paise"],
                                      "reference": f"item refund: {reason}"[:120], "staff_id": staff.get("id"),
                                      "created_at": at})
    sync_payment(order, at)
    log(order, staff, "order.remove_items",
        f"Took {', '.join(f'{r['qty']} x {r['name']}' for r in plan['removed'])} off order {order.get('code')}: {reason}",
        amount=sum(r["amount_paise"] for r in plan["removed"]), approved_by=approved.get("id"))
    _finish_if_stations_done(order)
    return 200, {"order": save(ctx.store, order), "preview": _screen(plan), "removed_lines": removed_lines,
                 "approved_by": approved, "razorpay_refunds": []}


@route("POST", "/api/orders/service-charge/remove")
def service_charge_remove(ctx: Context):
    staff = need(ctx, "counter")
    ids = ctx.body.get("order_ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 30 or any(as_int(i) is None for i in ids):
        raise Refused(400, "Which orders?")
    out, taken = [], 0
    for i in ids:
        order = touch(load(ctx.store, i, missing_status=404))
        if order.get("status") == "cancelled" or order.get("payment_status") in ("paid", "refunded"):
            raise Refused(409, "This order is already paid. Use Refund to give money back.")
        svc = int(order.get("service_charge_paise") or 0)
        if svc:
            gst = order["hub_gst"]
            food = int(order["subtotal_paise"]) - int(order.get("discount_paise") or 0)
            taxable = food + int(order.get("packaging_paise") or 0)
            order["service_charge_paise"] = 0
            order["tax_paise"] = tax_for(taxable, gst["rate"], gst["inclusive"])
            order["total_paise"] = (taxable if gst["inclusive"] else taxable + order["tax_paise"]) + int(order.get("delivery_fee_paise") or 0)
            sync_payment(order, now_iso())
            log(order, staff, "order.service_charge_off", f"Service charge taken off order {order.get('code')}", amount=svc)
            taken += svc
        out.append(save(ctx.store, order))
    return 200, {"orders": out, "taken_off_paise": taken}


# ------------------------------------------------------------------ tables


@route("POST", "/api/tables/{number}/move")
def move_table(ctx: Context):
    staff = need(ctx, "counter")
    to = as_int(ctx.body.get("to"))
    if to is None or not 1 <= to <= 999:
        raise Refused(400, "Which table should they move to?")
    copy = Copy(ctx.store)
    frm = as_int(ctx.params["number"]) if str(ctx.params["number"]).isdigit() else None
    if frm is None:
        frm = int(ctx.params["number"]) if str(ctx.params["number"]).lstrip("-").isdigit() else None
    src = next((t for t in copy.tables if t.get("number") == frm), None)
    if not src:
        raise Refused(404, f"There is no table {ctx.params['number']}")
    dest = copy.table_by_number(to)
    if not dest:
        raise Refused(404, f"There is no table {to}")
    if dest["id"] == src["id"]:
        raise Refused(400, "Pick a different table to move to")
    orders = _all(ctx)
    moving = [o for o in orders if o.get("table_id") == src["id"] and o.get("status") not in ("closed", "cancelled")]
    if not moving:
        raise Refused(409, f"Nothing is open on table {src['number']}")
    merged = any(o.get("table_id") == dest["id"] and o.get("status") not in ("closed", "cancelled") for o in orders)
    out = []
    for o in moving:
        touch(o)
        o["table_id"] = dest["id"]
        o["table_number"] = dest["number"]
        log(o, staff, "table.merge" if merged else "table.move",
            f"Order {o.get('code')} moved from table {src['number']} to table {dest['number']}")
        out.append(save(ctx.store, o))
    return 200, {"from": src["number"], "to": dest["number"], "merged": merged, "orders": out}


@route("POST", "/api/tables/{number}/free")
def free_table(ctx: Context):
    need(ctx, "counter")
    copy = Copy(ctx.store)
    n = as_int(int(ctx.params["number"])) if str(ctx.params["number"]).isdigit() else None
    if n is None or not any(t.get("number") == n for t in copy.tables):
        raise Refused(404, "Table not found")
    return 200, {"ok": True, "released": 0}


# ------------------------------------------------------------------ cash drawer


@route("GET", "/api/cash/current")
def cash_current(ctx: Context):
    need(ctx, "counter")
    drawer = Copy(ctx.store).drawer
    if not drawer:
        # Opening the drawer needs live; answering "none" would make the till
        # ask for it. An error lets the sale go ahead, as the POS intends for
        # a server that cannot be asked.
        raise Refused(503, "The drawer is opened and counted on live. Billing carries on without it meanwhile.")
    extra_in = extra_out = 0
    for o in ctx.store.orders():
        for p in o.get("hub_payments") or []:
            if p["method"] == "cash":
                if p["amount_paise"] > 0:
                    extra_in += p["amount_paise"]
                else:
                    extra_out += -p["amount_paise"]
    figures = dict(drawer.get("figures") or {})
    figures["cash_sales_paise"] = int(figures.get("cash_sales_paise") or 0) + extra_in
    figures["cash_refunds_paise"] = int(figures.get("cash_refunds_paise") or 0) + extra_out
    figures["expected_paise"] = int(figures.get("expected_paise") or 0) + extra_in - extra_out
    return 200, {"session": {**drawer, "figures": figures, "expected_cash_paise": figures["expected_paise"]}}


@route("POST", "/api/cash/open")
def cash_open(ctx: Context):
    need(ctx, "counter")
    raise Refused(503, NEEDS_INTERNET)


@route("POST", "/api/cash/move")
def cash_move(ctx: Context):
    need(ctx, "counter")
    raise Refused(503, NEEDS_INTERNET)


@route("POST", "/api/cash/close")
def cash_close(ctx: Context):
    need(ctx, "counter")
    raise Refused(503, NEEDS_INTERNET)


# ------------------------------------------------------------------ the rest


@route("GET", "/api/auth/dev-accounts")
def dev_accounts(ctx: Context):
    raise Refused(404, "Not found")


_ = (NOT_STARTED, math)
