"""The bill format: same answers as the POS and Railway, bill for bill."""

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from offline_server.schemas import OfflineBill, js_round, tax_for

POS_BILLS = json.loads((Path(__file__).parent / "fixtures" / "pos_bills.json").read_text())


def good_bill() -> dict:
    return copy.deepcopy(POS_BILLS[0])


def test_every_pos_priced_bill_is_accepted():
    for raw in POS_BILLS:
        OfflineBill.model_validate(raw)


def test_fixture_reaches_the_rounding_halves():
    # The parity test only means something if it includes the bills where
    # Python's round() and JavaScript's Math.round() would disagree.
    halves = 0
    for raw in POS_BILLS:
        t = raw["totals"]
        taxable = t["subtotal_paise"] + t["packaging_paise"]
        if t["gst_rate"] and not t["gst_inclusive"]:
            x = taxable * t["gst_rate"]
            if round(x) != js_round(x):
                halves += 1
    assert halves > 0


def test_js_round_sends_halves_up():
    assert js_round(2.5) == 3
    assert js_round(3.5) == 4
    assert js_round(2.4999) == 2
    assert round(2.5) == 2  # why js_round exists


def test_tax_matches_known_bills():
    assert tax_for(10000, 0.05, False) == 500
    assert tax_for(10500, 0.05, True) == 500
    assert tax_for(10000, 0, False) == 0
    assert tax_for(0, 0.18, False) == 0


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda b: b["totals"].update(tax_paise=b["totals"]["tax_paise"] + 1), "GST"),
        (lambda b: b["totals"].update(subtotal_paise=b["totals"]["subtotal_paise"] + 1), "subtotal"),
        (lambda b: b["totals"].update(total_paise=b["totals"]["total_paise"] + 1), "add up"),
        (lambda b: b["totals"].update(gst_rate=0.1), "slab"),
        (lambda b: b["totals"].update(packaging_paise=20001), "packaging"),
        (lambda b: b.update(pay_method="card"), "pay_method"),
        (lambda b: b.update(ref="K7QX7"), "ref"),
        (lambda b: b.update(ref="K7QX-1234567"), "ref"),
        (lambda b: b.update(invoice_no="  "), "invoice_no"),
        (lambda b: b.update(placed_at="2026-11-26T09:00:00"), "placed_at"),
        (lambda b: b.update(lines=[]), "lines"),
        (lambda b: b["lines"][0].update(qty=0), "qty"),
        (lambda b: b["lines"][0].update(qty=51), "qty"),
        (lambda b: b["lines"][0].update(qty="2"), "qty"),
        (lambda b: b["lines"][0].update(unit_price_paise=1_000_001), "unit_price_paise"),
        (lambda b: b["lines"][0].update(name="   "), "name"),
        (lambda b: b["lines"][0].update(variant_id=1, combo_id=1), "variant or a combo"),
        (lambda b: b["lines"][0].update(variant_id=None, combo_id=None), "variant or a combo"),
    ],
)
def test_bills_railway_would_refuse_are_refused_here(change, why):
    bill = good_bill()
    change(bill)
    with pytest.raises(ValidationError, match=why):
        OfflineBill.model_validate(bill)


def test_forty_lines_is_the_most():
    bill = good_bill()
    line = dict(bill["lines"][0], qty=1)
    bill["lines"] = [line] * 41
    bill["totals"]["subtotal_paise"] = line["unit_price_paise"] * 41
    with pytest.raises(ValidationError, match="lines"):
        OfflineBill.model_validate(bill)
