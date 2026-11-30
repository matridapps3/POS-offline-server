"""The hub's pricing gives exactly what live's pricing gives, paisa for paisa.

tests/vectors/pricing.json was written by SERVER/scripts/pricing-vectors.mjs,
running live's real priceCart over a spread of carts and settings. Every one
is priced again here in Python and must come out identical, errors included.
"""

import json
from pathlib import Path

import pytest

from offline_server.hub.pricing import PricingError, price_cart

DATA = json.loads((Path(__file__).parent / "vectors" / "pricing.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("vector", DATA["vectors"], ids=[v["name"] for v in DATA["vectors"]])
def test_same_as_live(vector):
    if "error" in vector:
        with pytest.raises(PricingError) as err:
            price_cart(DATA["snapshot"], vector["cart"], vector["opts"])
        assert str(err.value) == vector["error"]["message"]
        assert err.value.unknown == vector["error"]["unknown"]
        assert err.value.unavailable == vector["error"]["unavailable"]
    else:
        assert price_cart(DATA["snapshot"], vector["cart"], vector["opts"]) == vector["result"]


def test_vectors_cover_money_paths():
    names = " ".join(v["name"] for v in DATA["vectors"] if "result" in v)
    for needed in ("gst5_inclusive", "service_odd", "stacked", "manual_capped", "combo_choice"):
        assert needed in names
