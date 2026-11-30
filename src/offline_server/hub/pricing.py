"""Pricing: a cart and the menu copy in, priced lines and totals out.

A line-for-line port of SERVER/lib/pricing.js, priceCart(). It must give the
same paise as live for every cart, because a bill the cafe hub prints during
an outage is later stored on live exactly as printed. tests/vectors/pricing.json
holds carts priced by live's own code (SERVER/scripts/pricing-vectors.mjs);
tests/test_hub_pricing.py fails if a single paisa differs, so a change on one
side that is missed on the other is caught before it reaches a customer.

JavaScript's rounding is kept where it differs from Python's: Math.round sends
halves up (Python's round() sends them to the even number), Math.trunc cuts
towards zero, and Math.floor rounds down.
"""

import math
import re
from typing import Any

MAX_QTY = 50
MAX_NOTE = 140

DISCOUNT_ORDER = ("pass", "happy_hour", "stamp", "points", "cashback", "referral", "manual")
# Only the discounts the cafe chose to give away share the margin ceiling.
CAPPED_KINDS = frozenset({"happy_hour", "manual"})


class PricingError(Exception):
    """The cart cannot be priced. Same messages as live's PricingError."""

    def __init__(
        self,
        message: str,
        *,
        unavailable: list | None = None,
        unknown: list | None = None,
        unavailable_variants: list | None = None,
        unavailable_combos: list | None = None,
    ) -> None:
        super().__init__(message)
        self.unavailable = unavailable or []
        self.unknown = unknown or []
        self.unavailable_variants = unavailable_variants or []
        self.unavailable_combos = unavailable_combos or []


def js_round(x: float) -> int:
    """Math.round: halves go up, including for negatives (-2.5 -> -2)."""
    return math.floor(x + 0.5)


def js_number(v: Any) -> float:
    """Number(v) for the values a cart or setting can hold; NaN as nan."""
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s == "":
        return 0.0
    try:
        return float(s)
    except ValueError:
        return math.nan


def js_trunc_or_zero(v: Any) -> int:
    """Math.trunc(Number(v)) || 0."""
    n = js_number(v)
    if math.isnan(n) or math.isinf(n):
        return 0
    return math.trunc(n)


def _get(mapping: dict | None, key: Any) -> Any:
    """Look up an id in a snapshot map whose keys came through JSON as text."""
    if not mapping or key is None:
        return None
    if key in mapping:
        return mapping[key]
    k = str(int(key)) if isinstance(key, float) and key.is_integer() else str(key)
    return mapping.get(k)


def clean_note(raw: Any) -> str | None:
    text = re.sub(r"\s+", " ", "" if raw is None else str(raw)).strip()[:MAX_NOTE]
    return text or None


def _is_qty(v: Any) -> int | None:
    """Number(v) as a whole quantity, or None when it is not one."""
    n = js_number(v)
    if math.isnan(n) or math.isinf(n) or n != math.floor(n):
        return None
    return int(n)


def resolve_addons(snapshot: dict, variant: dict, ids: Any) -> list[dict]:
    raw = ids if isinstance(ids, list) else []
    unique: list[float] = []
    for x in raw:
        n = js_number(x)
        if n not in unique:
            unique.append(n)
    chosen = []
    per_group: dict[Any, int] = {}
    for n in unique:
        opt = None if math.isnan(n) else _get(snapshot.get("addons"), int(n) if n.is_integer() else n)
        if not opt or opt.get("item_id") != variant.get("item_id"):
            raise PricingError("That add-on is not on the menu for this item")
        group = _get(snapshot.get("addonGroups"), opt.get("group_id"))
        if not opt.get("available"):
            raise PricingError(f"{opt.get('name')} is sold out")
        gid = opt.get("group_id")
        per_group[gid] = per_group.get(gid, 0) + 1
        max_select = (group or {}).get("max_select") or 0
        if max_select > 0 and per_group[gid] > max_select:
            raise PricingError(f"Pick at most {max_select} from {group.get('name')}")
        chosen.append(
            {
                "id": opt.get("id"),
                "group": (group or {}).get("name") or "",
                "name": opt.get("name"),
                "price_paise": opt.get("price_paise"),
            }
        )
    return chosen


def resolve_choices(combo: dict, raw: Any, snapshot: dict) -> list[dict]:
    groups = combo.get("groups") or []
    picks = raw if isinstance(raw, list) else []
    if not groups:
        if picks:
            raise PricingError(f"{combo.get('name')} has nothing to choose")
        return []
    by_group = {g["id"]: g for g in groups}
    for p in picks:
        gid = js_number((p or {}).get("group_id"))
        if math.isnan(gid) or int(gid) not in by_group or not gid.is_integer():
            raise PricingError(f"That choice is not part of {combo.get('name')}")
    out: dict[str, dict] = {}
    for g in groups:
        mine = [p for p in picks if js_number(p.get("group_id")) == g["id"]]
        if len(mine) != g.get("pick"):
            raise PricingError(f'{combo.get("name")}: pick {g.get("pick")} for "{g.get("name")}"')
        for p in mine:
            vid = js_number(p.get("variant_id"))
            opt = next((o for o in g.get("options") or [] if o.get("variant_id") == vid), None)
            if not opt:
                raise PricingError(f'That is not one of the choices for "{g.get("name")}"')
            variant = _get(snapshot.get("variants"), opt.get("variant_id"))
            if not opt.get("available") or not (variant or {}).get("available"):
                raise PricingError(f"{opt.get('name')} is sold out")
            key = f"{g['id']}:{opt['variant_id']}"
            prev = out.get(key)
            out[key] = {
                "group_id": g["id"],
                "variant_id": opt["variant_id"],
                "qty": (prev["qty"] if prev else 0) + 1,
                "name": opt.get("name"),
            }
    return list(out.values())


def price_cart(snapshot: dict, cart: dict, opts: dict | None = None) -> dict:
    """priceCart(snapshot, cart, opts), answering the same dict live does."""
    opts = opts or {}
    gst_rate = opts.get("gstRate", 0)
    gst_inclusive = bool(opts.get("gstInclusive", False))
    discounts = opts.get("discounts") or []
    max_discount_pct = opts.get("maxDiscountPct", 100)
    packaging_in = opts.get("packagingPaise", 0)
    service_rate = opts.get("serviceRate", 0)

    raw_lines = (cart or {}).get("lines")
    raw_lines = raw_lines if isinstance(raw_lines, list) else []
    if not raw_lines:
        raise PricingError("Cart is empty")

    unknown: list = []
    unavailable: list = []
    unavailable_variants: list = []
    unavailable_combos: list = []
    lines: list[dict] = []

    for line in raw_lines:
        qty = _is_qty(line.get("qty"))
        if qty is None or qty < 1 or qty > MAX_QTY:
            raise PricingError(f"Invalid quantity: {_js_str(line.get('qty'))}")
        note = clean_note(line.get("note"))

        if line.get("combo_id") is not None:
            addon_ids = line.get("addon_ids")
            if isinstance(addon_ids, list) and addon_ids:
                raise PricingError("Add-ons can only go on a single item, not a combo")
            combo = _get(snapshot.get("combos"), line["combo_id"])
            if not combo:
                unknown.append(line["combo_id"])
                continue
            if not combo.get("available"):
                unavailable.append(line["combo_id"])
                unavailable_combos.append(line["combo_id"])
                continue
            choices = resolve_choices(combo, line.get("choices"), snapshot)
            if choices:
                picked = ", ".join(f"{c['qty']} x {c['name']}" if c["qty"] > 1 else c["name"] for c in choices)
                name = f"{combo['name']} ({picked})"[:200]
            else:
                name = combo["name"]
            lines.append(
                {
                    "combo_id": combo["id"],
                    "variant_id": None,
                    "name_snapshot": name,
                    "unit_price_paise": combo["price_paise"],
                    "qty": qty,
                    "line_total_paise": combo["price_paise"] * qty,
                    "addons": [],
                    "note": note,
                    "choices": choices,
                }
            )
            continue

        variant = _get(snapshot.get("variants"), line.get("variant_id"))
        if not variant:
            unknown.append(line.get("variant_id"))
            continue
        if not variant.get("available"):
            unavailable.append(variant["id"])
            unavailable_variants.append(variant["id"])
            continue
        item_name = _get(snapshot.get("itemName"), variant.get("item_id")) or ""
        addons = resolve_addons(snapshot, variant, line.get("addon_ids"))
        unit = variant["price_paise"] + sum(a["price_paise"] for a in addons)
        lines.append(
            {
                "combo_id": None,
                "variant_id": variant["id"],
                "name_snapshot": f"{item_name} - {variant['name']}" if item_name else variant["name"],
                "unit_price_paise": unit,
                "qty": qty,
                "line_total_paise": unit * qty,
                "addons": addons,
                "note": note,
            }
        )

    if unknown:
        raise PricingError("Unknown menu entries in cart", unknown=unknown)
    if unavailable:
        raise PricingError(
            "Some items are no longer available",
            unavailable=unavailable,
            unavailable_variants=unavailable_variants,
            unavailable_combos=unavailable_combos,
        )

    subtotal = sum(line["line_total_paise"] for line in lines)

    seen: set[str] = set()
    applied: list[dict] = []
    discount = 0
    pct = js_number(max_discount_pct)
    pct = 100.0 if math.isnan(pct) else max(0.0, min(100.0, pct))
    ceiling = math.floor(subtotal * pct / 100)
    capped_so_far = 0

    for kind in DISCOUNT_ORDER:
        if kind in seen:
            continue
        d = next((x for x in discounts if x.get("kind") == kind), None)
        if not d:
            continue
        seen.add(kind)
        if kind in CAPPED_KINDS:
            room = min(subtotal - discount, ceiling - capped_so_far)
        else:
            room = subtotal - discount
        amount = max(0, min(js_trunc_or_zero(d.get("amount_paise")), room))
        if amount == 0:
            continue
        discount += amount
        if kind in CAPPED_KINDS:
            capped_so_far += amount
        applied.append({"kind": kind, "amount_paise": amount, "reference": d.get("reference")})

    after_discount = subtotal - discount
    rate_n = js_number(gst_rate)
    rate = rate_n if rate_n > 0 else 0.0
    pack_n = js_number(packaging_in)
    packaging = max(0, js_round(0 if math.isnan(pack_n) else pack_n))
    svc_n = js_number(service_rate)
    service = max(0, js_round(after_discount * (0 if math.isnan(svc_n) else svc_n)))
    taxable = after_discount + packaging + service
    if gst_inclusive:
        tax = taxable - js_round(taxable / (1 + rate))
    else:
        tax = js_round(taxable * rate)

    return {
        "lines": lines,
        "discounts": applied,
        "subtotal_paise": subtotal,
        "discount_paise": discount,
        "packaging_paise": packaging,
        "service_charge_paise": service,
        "tax_paise": tax,
        "total_paise": taxable if gst_inclusive else taxable + tax,
    }


def _js_str(v: Any) -> str:
    """String(v) the way a template literal prints it, for error messages."""
    if v is None:
        return "undefined"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)
