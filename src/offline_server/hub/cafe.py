"""The shared pieces of the hub's cafe rules: the copy of live, orders, money.

Everything here follows live's own code, named beside each function, so a
reader can hold the two side by side. Orders are kept in live's exact shape
(lib/orders.js, hydrateMany), plus a few hub_ fields that say what the hub
did to them, which live reads back when the order is handed over:

  hub_gst         the GST rate and basis the bill was priced at
  hub_payments    money taken (or given back, negative) at the hub
  hub_voids       items taken off at the hub
  hub_log         activity-log lines for live's log
  hub_base_paid   what live had already recorded as paid, for a live order
  hub_cancelled_from  the status an order was cancelled from
"""

import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Any

from .engine import Refused
from .pricing import PricingError, js_round, price_cart
from .store import HUB_ID_BASE, HubStore, now_iso

IST = timedelta(hours=5, minutes=30)
OPEN_STATUSES = ("placed", "accepted", "preparing", "ready")
NOT_STARTED = ("pending_payment", "placed", "accepted")
STATION_KEYS = ("bakery", "grill", "drinks")
KNOWN_RATES = (0, 0.05, 0.12, 0.18, 0.28)
TRANSITIONS = {
    "pending_payment": ("placed", "cancelled"),
    "placed": ("accepted", "cancelled"),
    "accepted": ("preparing", "cancelled"),
    "preparing": ("ready", "cancelled"),
    "ready": ("closed", "cancelled"),
    "closed": (),
    "cancelled": (),
}
# The hub's own device name, in its invoice numbers and references.
DEVICE = "HUB"


# ------------------------------------------------------------------ time


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return None


def ist_day_key(dt: datetime | None = None) -> str:
    return ((dt or datetime.now(UTC)).astimezone(UTC) + IST).date().isoformat()


def ist_financial_year(dt: datetime | None = None) -> str:
    d = ((dt or datetime.now(UTC)).astimezone(UTC) + IST).date()
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start % 100:02d}-{(start + 1) % 100:02d}"


def ist_weekday(dt: datetime) -> int:
    """0 = Sunday, as JavaScript's getUTCDay on the IST-shifted time."""
    return ((dt.astimezone(UTC) + IST).isoweekday()) % 7


def ist_minutes(dt: datetime) -> int:
    t = dt.astimezone(UTC) + IST
    return t.hour * 60 + t.minute


def hhmm(text: str | None) -> int:
    try:
        h, m = str(text or "0:0").split(":")[:2]
        return int(h) * 60 + int(m)
    except ValueError:
        return 0


def in_window(dt: datetime, start: str, end: str) -> bool:
    """istWindowContains: a window that runs past midnight wraps."""
    now, a, b = ist_minutes(dt), hhmm(start), hhmm(end)
    return a <= now < b if b >= a else now >= a or now < b


def rupees(paise: int) -> str:
    """₹ with paise only when there are some (bill-actions.js, rupees)."""
    whole, part = divmod(abs(int(paise)), 100)
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{whole}" + (f".{part:02d}" if part else "")


# ------------------------------------------------------------------ the copy


def scheduled_menu(menu: dict, schedule, now: datetime | None = None) -> dict:
    """The menu copy as it stands now: if a time window has opened or closed
    since the copy was taken (breakfast ending during an outage), what is on
    is taken from live's own schedule of those changes (hubState,
    menu_schedule). Without a schedule, or before its first change, the copy
    is used as it is."""
    if not menu or not isinstance(schedule, list) or not schedule:
        return menu
    now = now or datetime.now(UTC)
    current = None
    for entry in schedule:
        try:
            at = datetime.fromisoformat(str(entry.get("at")).replace("Z", "+00:00"))
        except (TypeError, ValueError, AttributeError):
            continue
        if at <= now:
            current = entry
    if current is None:
        return menu
    items_on = {int(i) for i in current.get("items") or []}
    variants_on = {int(i) for i in current.get("variants") or []}
    combos_on = {int(i) for i in current.get("combos") or []}
    out = dict(menu)
    out["variants"] = {
        k: {**v, "available": int(v.get("id", k)) in variants_on} for k, v in (menu.get("variants") or {}).items()
    }
    out["items"] = [
        {
            **item,
            "available": int(item.get("id")) in items_on,
            "variants": [{**v, "available": int(v.get("id")) in variants_on} for v in item.get("variants") or []],
        }
        for item in menu.get("items") or []
    ]
    combos = {}
    for k, c in (menu.get("combos") or {}).items():
        groups = [
            {**g, "options": [{**o, "available": int(o.get("variant_id") or 0) in variants_on} for o in g.get("options") or []]}
            for g in c.get("groups") or []
        ]
        combos[k] = {**c, "groups": groups, "available": int(c.get("id", k)) in combos_on}
    out["combos"] = combos
    return out


# ------------------------------------------------------------------ stock
#
# Live counts some items (items.stock_qty) and refuses an order once one runs
# short (orders.js, takeStock). The copy carries those counts (hubState,
# stock); during an outage the hub takes off what it has sold and not yet
# handed back, so it stops at the count too instead of overselling. Anything
# unexpected here lets the order through: billing must never stop over this.

stock_log = logging.getLogger("offline_server")


def _fold_items(menu: dict, combo_items: dict, counted: dict[int, int], lines) -> dict[int, int]:
    """itemDemand (orders.js): lines folded into how many of each counted item they use."""
    need: dict[int, int] = {}

    def add(item_id, qty) -> None:
        item_id = int(item_id or 0)
        if item_id in counted and qty > 0:
            need[item_id] = need.get(item_id, 0) + int(qty)

    def item_of(variant_id):
        v = _snap_get(menu.get("variants"), variant_id)
        return v.get("item_id") if isinstance(v, dict) else None

    for line in lines or []:
        qty = int(line.get("qty") or 0)
        if line.get("variant_id") is not None:
            add(item_of(line["variant_id"]), qty)
        elif line.get("combo_id") is not None:
            for item_id, each in _snap_get(combo_items, line["combo_id"]) or []:
                add(item_id, int(each or 1) * qty)
            choices = line.get("choices")
            if isinstance(choices, list):
                picked = [(c.get("variant_id"), int(c.get("qty") or 1)) for c in choices if isinstance(c, dict)]
            else:
                picked = [(p.get("variant_id"), int(p.get("each") or 1))
                          for p in line.get("parts") or [] if isinstance(p, dict) and p.get("chosen")]
            for variant_id, each in picked:
                if variant_id is not None:
                    add(item_of(variant_id), each * qty)
    return need


def _snap_get(mapping, key):
    if not isinstance(mapping, dict) or key is None:
        return None
    return mapping.get(key) if key in mapping else mapping.get(str(key))


def stock_left(store: HubStore, menu: dict) -> dict[int, int] | None:
    """How many of each counted item are left at the hub: live's count less
    what the hub sold and has not handed back yet. None when nothing is counted."""
    try:
        stock = store.get_meta("state:stock")
        if not isinstance(stock, dict) or not isinstance(stock.get("counted"), dict) or not stock["counted"]:
            return None
        counted = {int(k): int(v or 0) for k, v in stock["counted"].items()}
        combo_items = stock.get("combo_items") if isinstance(stock.get("combo_items"), dict) else {}
        used: dict[int, int] = {}
        for body in store.unsent_bodies():
            if body.get("status") == "cancelled":
                continue
            new_lines = [line for line in body.get("lines") or [] if line.get("hub_new")]
            for item_id, n in _fold_items(menu, combo_items, counted, new_lines).items():
                used[item_id] = used.get(item_id, 0) + n
        return {item_id: n - used.get(item_id, 0) for item_id, n in counted.items()}
    except Exception:
        stock_log.exception("could not work out the stock left; not limiting sales by it")
        return None


def stock_short(store: HubStore, menu: dict, lines) -> list[str]:
    """What an order would take beyond the stock left, worded like live's
    takeStock: "Brownie (only 2 left)" or "Brownie (sold out)". Empty when it fits."""
    try:
        left = stock_left(store, menu)
        if not left:
            return []
        stock = store.get_meta("state:stock") or {}
        combo_items = stock.get("combo_items") if isinstance(stock.get("combo_items"), dict) else {}
        want = _fold_items(menu, combo_items, {k: 0 for k in left}, lines)
        names = {int(i.get("id") or 0): i.get("name") for i in menu.get("items") or [] if isinstance(i, dict)}
        short = []
        for item_id, n in want.items():
            have = left.get(item_id, 0)
            if n > have:
                name = names.get(item_id) or f"Item {item_id}"
                short.append(f"{name} (only {have} left)" if have > 0 else f"{name} (sold out)")
        return short
    except Exception:
        stock_log.exception("could not check the stock for an order; letting it through")
        return []


def stock_menu(menu: dict, left: dict[int, int] | None, combo_items: dict | None) -> dict:
    """The menu with a counted item that has run out at the hub shown as sold
    out, the way live shows one at zero (menu.js). Unchanged when nothing is counted."""
    if not menu or not left:
        return menu
    try:
        gone = {item_id for item_id, n in left.items() if n <= 0}
        if not gone:
            return menu
        variant_item = {}
        out = dict(menu)
        variants = {}
        for k, v in (menu.get("variants") or {}).items():
            variant_item[str(v.get("id", k))] = int(v.get("item_id") or 0)
            variants[k] = {**v, "available": False} if int(v.get("item_id") or 0) in gone else v
        out["variants"] = variants
        out["items"] = [
            {**item, "available": False,
             "variants": [{**v, "available": False} for v in item.get("variants") or []]}
            if int(item.get("id") or 0) in gone else item
            for item in menu.get("items") or []
        ]
        combos = {}
        for k, c in (menu.get("combos") or {}).items():
            parts_gone = any(int(item_id or 0) in gone for item_id, _ in _snap_get(combo_items or {}, c.get("id", k)) or [])
            groups = [
                {**g, "options": [
                    {**o, "available": False} if variant_item.get(str(o.get("variant_id"))) in gone else o
                    for o in g.get("options") or []
                ]}
                for g in c.get("groups") or []
            ]
            combos[k] = {**c, "groups": groups, **({"available": False} if parts_gone else {})}
        out["combos"] = combos
        return out
    except Exception:
        stock_log.exception("could not mark sold-out items on the menu copy; showing it as it is")
        return menu


class Copy:
    """The hub's copy of live, read once per call."""

    def __init__(self, store: HubStore) -> None:
        self.store = store
        self.menu: dict = scheduled_menu(store.get_meta("state:menu") or {}, store.get_meta("state:menu_schedule"))
        stock = store.get_meta("state:stock")
        if isinstance(stock, dict) and stock.get("counted"):
            self.menu = stock_menu(self.menu, stock_left(store, self.menu), stock.get("combo_items"))
        self.kitchen: dict = store.get_meta("state:kitchen") or {"variants": {}, "combos": {}}
        self.tables: list = store.get_meta("state:tables") or []
        self.pricing: dict = store.get_meta("state:pricing") or {}
        self.offers: dict = store.get_meta("state:offers") or {"list": [], "scopes": {}}
        self.pos_settings: dict = store.get_meta("state:pos_settings") or {}
        self.waiters: list = store.get_meta("state:waiters") or []
        self.drawer: dict | None = store.get_meta("state:drawer")

    @property
    def ready(self) -> bool:
        return bool(self.menu.get("variants") is not None and self.pricing)

    def require(self) -> None:
        if not self.ready:
            raise Refused(
                503,
                "The counter PC has no copy of the menu yet. It takes one as soon as the internet is up.",
            )

    def table_by_number(self, number: int) -> dict | None:
        return next((t for t in self.tables if t.get("number") == number and t.get("active")), None)

    def table_by_id(self, table_id) -> dict | None:
        return next((t for t in self.tables if t.get("id") == table_id), None)

    def gst(self) -> tuple[float, bool]:
        return float(self.pricing.get("gst_rate") or 0), bool(self.pricing.get("gst_inclusive"))

    def charges(self, table_id, service_charge: bool = True) -> dict:
        """chargesFor for a counter order (orders.js:503-512)."""
        if not self.pricing.get("charges_ready", True):
            return {"packagingPaise": 0, "serviceRate": 0}
        dine_in = table_id is not None
        pct = float(self.pricing.get("service_charge_pct") or 0)
        return {
            "packagingPaise": 0 if dine_in else max(0, int(self.pricing.get("packaging_fee_paise") or 0)),
            "serviceRate": pct / 100 if dine_in and service_charge and pct > 0 else 0,
        }

    def max_discount_pct(self) -> float:
        n = self.pricing.get("max_discount_pct")
        return 30.0 if n is None else max(0.0, min(100.0, float(n)))


# ------------------------------------------------------------------ offers


def resolve_for_discounts(menu: dict, cart_lines: list[dict]) -> list[dict]:
    """resolveForDiscounts (orders.js:404-422): menu prices, add-ons left out."""
    out = []
    variants, combos = menu.get("variants") or {}, menu.get("combos") or {}
    for line in cart_lines:
        try:
            qty = int(line.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if line.get("combo_id") is not None:
            src = combos.get(str(line["combo_id"]))
            if not src:
                continue
            out.append({"variant_id": None, "combo_id": src["id"], "qty": qty,
                        "line_total_paise": src["price_paise"] * qty})
        else:
            src = variants.get(str(line.get("variant_id")))
            if not src:
                continue
            out.append({"variant_id": src["id"], "combo_id": None, "qty": qty,
                        "line_total_paise": src["price_paise"] * qty})
    return out


def offer_discounts(copy: Copy, resolved: list[dict], now: datetime) -> list[dict]:
    """offerDiscountsFor (offers.js:42-61): the single best running offer."""
    if not resolved:
        return []
    day_bit = 1 << ist_weekday(now)
    best = None
    scopes = copy.offers.get("scopes") or {}
    for offer in copy.offers.get("list") or []:
        if not offer.get("active") or not (int(offer.get("days_mask") or 0) & day_bit):
            continue
        if not in_window(now, offer.get("start_time"), offer.get("end_time")):
            continue
        scope_id = offer.get("scope_category_id")
        if scope_id:
            scope = set(scopes.get(str(scope_id)) or [])
            in_scope = [line for line in resolved if line["variant_id"] in scope]
        else:
            in_scope = resolved
        if not in_scope:
            continue
        subtotal = sum(line["line_total_paise"] for line in in_scope)
        flat = float(offer.get("amount_off_paise") or 0)
        amount = min(int(flat), subtotal) if flat > 0 else math.floor(subtotal * float(offer.get("percent_off") or 0) / 100)
        if amount <= 0:
            continue
        if best is None or amount > best["amount_paise"]:
            best = {"kind": "happy_hour", "amount_paise": amount, "reference": offer.get("name")}
    return [best] if best else []


# ------------------------------------------------------------------ pricing


def price(copy: Copy, cart: dict, discounts: list[dict], *, table_id=None, service_charge=True, over_limit=False) -> dict:
    """Price a counter cart the way placeOrder does, or refuse as live does."""
    rate, inclusive = copy.gst()
    opts = {
        "gstRate": rate,
        "gstInclusive": inclusive,
        "discounts": discounts,
        "maxDiscountPct": 100 if over_limit else copy.max_discount_pct(),
        **copy.charges(table_id, service_charge),
    }
    try:
        return price_cart(copy.menu, cart, opts)
    except PricingError as err:
        raise Refused(
            409,
            str(err),
            unavailable=err.unavailable,
            unknown=err.unknown,
            unavailable_variants=err.unavailable_variants,
            unavailable_combos=err.unavailable_combos,
        ) from err


def tax_for(taxable: int, rate: float, inclusive: bool) -> int:
    if not rate > 0 or taxable <= 0:
        return 0
    return taxable - js_round(taxable / (1 + rate)) if inclusive else js_round(taxable * rate)


# ------------------------------------------------------------------ kitchen plan


def plan_line(copy: Copy, line: dict) -> tuple[str | None, list | None]:
    """Where a new line is made (kitchenPlan, orders.js:136-191)."""
    if line.get("combo_id") is None:
        return (copy.kitchen.get("variants") or {}).get(str(line["variant_id"])), None
    qty = int(line["qty"])
    parts = [
        {"name": p["name"], "qty": int(p.get("qty") or 0) * qty, "station": p.get("station")}
        for p in (copy.kitchen.get("combos") or {}).get(str(line["combo_id"]), [])
    ]
    item_name = copy.menu.get("itemName") or {}
    variants = copy.menu.get("variants") or {}
    for c in line.get("choices") or []:
        v = variants.get(str(c["variant_id"]))
        if not v:
            continue
        parts.append(
            {
                "name": f"{item_name.get(str(v['item_id']), '')} - {v['name']}",
                "qty": int(c["qty"]) * qty,
                "station": (copy.kitchen.get("variants") or {}).get(str(c["variant_id"])),
                "chosen": True,
                "variant_id": c["variant_id"],
                "each": int(c["qty"]),
            }
        )
    return None, parts or None


# ------------------------------------------------------------------ orders


def next_id(store: HubStore, kind: str) -> int:
    return HUB_ID_BASE + store.next_counter(f"id:{kind}")


def next_invoice(copy: Copy, store: HubStore, now: datetime) -> str:
    """The hub's own invoice series, CTC/26-27/HUB-00001: never one of live's."""
    fy = ist_financial_year(now)
    known = store.get_meta("state:hub_invoice_last") or {}
    floor = int(known.get("seq") or 0) if known.get("fy") == fy else 0
    key = f"invoice:{fy}"
    if (store.get_meta(key) or 0) < floor:
        store.set_meta(key, floor)
    seq = store.next_counter(key)
    prefix = str(copy.pricing.get("invoice_prefix") or "CTC").strip() or "CTC"
    return f"{prefix}/{fy}/{DEVICE}-{seq:05d}"


def next_code(store: HubStore, day: str) -> str:
    """H1, H2, ... each day: never one of live's plain numbers, and never below
    the highest H code live already holds today (a hub reinstalled mid-day)."""
    key = f"code:{day}"
    known = store.get_meta("state:hub_code_last") or {}
    floor = int(known.get("seq") or 0) if known.get("day_key") == day else 0
    if (store.get_meta(key) or 0) < floor:
        store.set_meta(key, floor)
    return f"H{store.next_counter(key)}"


def paid_so_far(order: dict) -> int:
    base = order.get("hub_base_paid")
    if base is None:
        base = int(order.get("amount_paid_paise") or 0) if not order.get("hub_payments") else 0
    return int(base) + sum(int(p["amount_paise"]) for p in order.get("hub_payments") or [])


def touch(order: dict) -> dict:
    """Mark a live order as changed at the hub: remember what live had paid,
    so money taken here adds to it rather than replacing it."""
    if order.get("hub_base_paid") is None:
        order["hub_base_paid"] = int(order.get("amount_paid_paise") or 0)
    order.setdefault("hub_payments", [])
    order.setdefault("hub_voids", [])
    order.setdefault("hub_log", [])
    if order.get("hub_gst") is None:
        order["hub_gst"] = detect_gst(order)
    return order


def detect_gst(order: dict) -> dict:
    """The rate and basis a live order was priced at, worked out from its own
    figures the way item-voids.js does (KNOWN_RATES)."""
    sub = int(order.get("subtotal_paise") or 0)
    disc = int(order.get("discount_paise") or 0)
    taxable = sub - disc + int(order.get("packaging_paise") or 0) + int(order.get("service_charge_paise") or 0)
    fee = int(order.get("delivery_fee_paise") or 0)
    inclusive = int(order.get("total_paise") or 0) - fee == taxable
    tax = int(order.get("tax_paise") or 0)
    rate = next((r for r in KNOWN_RATES if tax_for(taxable, r, inclusive) == tax), 0)
    return {"rate": rate, "inclusive": inclusive}


def sync_payment(order: dict, now: str) -> None:
    """syncPaymentStatus (orders.js:1264-1283), with the computed fields."""
    paid = paid_so_far(order)
    total = int(order.get("total_paise") or 0)
    if order.get("payment_status") != "refunded":
        if paid <= 0:
            order["payment_status"] = "unpaid"
        elif paid >= total:
            order["payment_status"] = "paid"
        else:
            order["payment_status"] = "part_paid"
    order["paid_at"] = (order.get("paid_at") or now) if order["payment_status"] == "paid" else (
        order.get("paid_at") if order["payment_status"] == "refunded" else None
    )
    order["amount_paid_paise"] = paid
    order["amount_due_paise"] = max(0, total - paid)


def log(order: dict, staff: dict | None, action: str, detail: str, *, amount: int | None = None, approved_by=None) -> None:
    order.setdefault("hub_log", []).append(
        {
            "action": action,
            "staff_id": (staff or {}).get("id"),
            "approved_by": approved_by,
            "amount_paise": amount,
            "detail": detail,
            "at": now_iso(),
        }
    )


def load(store: HubStore, order_id, *, missing_status: int = 409) -> dict:
    try:
        oid = int(order_id)
    except (TypeError, ValueError):
        raise Refused(missing_status, "Order not found") from None
    moved = store.get_meta(f"moved:{oid}")
    order = store.order(int(moved) if moved else oid)
    if not order:
        raise Refused(missing_status, "Order not found")
    return order


def save(store: HubStore, order: dict) -> dict:
    row = store.order_row(order["id"])
    if row is None:
        store.save_order(order, origin="hub", ref=order.get("offline_ref"))
    else:
        store.save_order(order)
    return public(order)


def public(order: dict) -> dict:
    """The order as the POS reads it: live's shape, the hub's notes left in."""
    out = dict(order)
    out.pop("delivery_otp", None)
    # Money taken method by method, as live hands it out (hydrateMany,
    # paid_by_method), so a split bill reads "Cash + UPI" offline too.
    out["paid_by_method"] = {m: v for m, v in amount_paid_by_method(order).items() if v > 0}
    return out


def kitchen_gate(o: dict) -> bool:
    """KITCHEN_GATE (orders.js:1533-1550)."""
    return (
        o.get("payment_status") == "paid"
        or int(o.get("is_tab") or 0) == 1
        or (o.get("channel") == "app_delivery" and o.get("status") != "pending_payment"
            and o.get("payment_status") != "refunded")
    )


def by_placed(orders: list[dict]) -> list[dict]:
    return sorted(orders, key=lambda o: (str(o.get("placed_at") or ""), int(o.get("id") or 0)))


def amount_paid_by_method(order: dict) -> dict[str, int]:
    """Money on the order by method. What live took is split the way live
    recorded it (hub_paid_by_method, sent with the copy), so a wallet or online
    part is never refunded as cash; anything that split does not cover is put
    under the order's payment method, as before."""
    out: dict[str, int] = {}
    base = order.get("hub_base_paid")
    base = int(order.get("amount_paid_paise") or 0) if base is None and not order.get("hub_payments") else int(base or 0)
    if base:
        split = order.get("hub_paid_by_method")
        covered = 0
        if isinstance(split, dict):
            for method, paise in split.items():
                paise = int(paise or 0)
                if paise:
                    out[method] = out.get(method, 0) + paise
                    covered += paise
        rest = base - covered
        if rest:
            method = order.get("payment_method") or "cash"
            out[method] = out.get(method, 0) + rest
    for p in order.get("hub_payments") or []:
        out[p["method"]] = out.get(p["method"], 0) + int(p["amount_paise"])
    return {m: v for m, v in out.items() if v != 0}


def stations_needed(order: dict) -> tuple[set[str], bool]:
    needed, unassigned = set(), False
    for line in order.get("lines") or []:
        for p in line.get("parts") or [{"station": line.get("station")}]:
            if p.get("station"):
                needed.add(p["station"])
            else:
                unassigned = True
    return needed, unassigned


def utc(dt: datetime | None = None) -> str:
    return (dt or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def as_int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None
