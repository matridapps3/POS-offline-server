"""An order as the POS reads it from the counter PC carries what was paid,
method by method, like live's (hydrateMany, paid_by_method), so a split bill
reads "Cash + UPI" during an outage too (found in the 4 Dec 2026 live test).
"""

import offline_server.app  # noqa: F401  (loads the hub modules in their usual order)
from offline_server.hub.cafe import public


def test_a_split_paid_at_the_counter_pc_lists_both_parts():
    order = {
        "id": 900000001, "payment_method": "upi_counter", "amount_paid_paise": 0, "hub_base_paid": 0,
        "hub_payments": [
            {"method": "cash", "amount_paise": 10000},
            {"method": "upi_counter", "amount_paise": 14098},
        ],
    }
    assert public(order)["paid_by_method"] == {"cash": 10000, "upi_counter": 14098}


def test_money_live_took_keeps_live_split_and_adds_the_counter_pc_part():
    order = {
        "id": 41, "payment_method": "cash", "amount_paid_paise": 5000, "hub_base_paid": 5000,
        "hub_paid_by_method": {"wallet": 5000},
        "hub_payments": [{"method": "cash", "amount_paise": 3000}],
    }
    assert public(order)["paid_by_method"] == {"wallet": 5000, "cash": 3000}


def test_a_refunded_part_drops_out_and_nothing_paid_lists_nothing():
    refunded = {
        "id": 900000002, "payment_method": "cash", "hub_base_paid": 0,
        "hub_payments": [
            {"method": "cash", "amount_paise": 6000},
            {"method": "upi_counter", "amount_paise": 4000},
            {"method": "upi_counter", "amount_paise": -4000},
        ],
    }
    assert public(refunded)["paid_by_method"] == {"cash": 6000}
    assert public({"id": 3, "amount_paid_paise": 0})["paid_by_method"] == {}


def test_the_delivery_code_is_still_left_out():
    assert "delivery_otp" not in public({"id": 4, "delivery_otp": "1234"})
