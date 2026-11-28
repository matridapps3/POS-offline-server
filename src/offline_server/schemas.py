"""The offline bill, the one shape the POS, this server and Railway all share.

It mirrors two pieces of the main repo exactly, and must change with them:

  - POS/src/screens/Billing.jsx, saveOffline(), which builds the bill, and
    POS/src/state/offline.jsx, recordBill(), which adds ref and invoice_no;
  - server/lib/offline-sync.js, checkOfflineBill(), which Railway uses to
    accept or refuse it at sync.

Checking the same rules here means a bill this server accepts is a bill
Railway will accept later, so nothing is found broken only after the outage.
"""

import math
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, StrictInt, StringConstraints, model_validator

# Bumped whenever the shape below changes, and shown on /status, so a POS and
# a server on different versions can tell before a bill is lost between them.
BILL_FORMAT = 1

GST_SLABS = (0, 0.05, 0.12, 0.18, 0.28)

# Same as REF in offline-sync.js: the till's id, a dash, the till's counter.
Ref = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]{2,12}-[0-9]{1,6}$")]
Paise = Annotated[StrictInt, Field(ge=0)]


def js_round(x: float) -> int:
    """JavaScript's Math.round: halves go up. Python's round() sends halves to
    the even number, which would put the GST one paisa off on some bills."""
    whole = math.floor(x)
    return whole + 1 if x - whole >= 0.5 else whole


def tax_for(taxable: int, rate: float, inclusive: bool) -> int:
    """GST in paise, the same sum as taxFor() in offline-sync.js."""
    if not rate > 0 or taxable <= 0:
        return 0
    if inclusive:
        return taxable - js_round(taxable / (1 + rate))
    return js_round(taxable * rate)


class Addon(BaseModel):
    # Railway never checks add-on ids, so neither does this; the POS sends
    # whatever its menu gave it.
    id: int | str | None = None
    name: str = ""
    price_paise: int = 0


class BillLine(BaseModel):
    variant_id: StrictInt | None = None
    combo_id: StrictInt | None = None
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    qty: Annotated[StrictInt, Field(ge=1, le=50)]
    unit_price_paise: Annotated[StrictInt, Field(ge=0, le=1_000_000)]
    addons: list[Addon] = []
    note: str | None = None

    @model_validator(mode="after")
    def one_kind(self) -> BillLine:
        if (self.variant_id is None) == (self.combo_id is None):
            raise ValueError("a line is a variant or a combo")
        return self


class BillTotals(BaseModel):
    subtotal_paise: Paise
    packaging_paise: Annotated[StrictInt, Field(ge=0, le=20_000)] = 0
    tax_paise: Paise
    total_paise: Paise
    gst_rate: float = 0
    gst_inclusive: bool = False


class OfflineBill(BaseModel):
    ref: Ref
    invoice_no: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    # The till's id. Railway takes 2 to 12 letters or digits for it; a longer
    # one would be refused with the whole batch, holding up every other bill.
    device: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]{2,12}$")] | None = None
    placed_at: AwareDatetime
    pay_method: Literal["cash", "upi_counter"]
    customer_name: str | None = None
    note: str | None = None
    lines: Annotated[list[BillLine], Field(min_length=1, max_length=40)]
    totals: BillTotals

    @model_validator(mode="after")
    def adds_up(self) -> OfflineBill:
        """The arithmetic Railway checks at sync, checked now instead."""
        t = self.totals
        if t.gst_rate not in GST_SLABS:
            raise ValueError(f"GST rate {t.gst_rate} is not a slab")
        subtotal = sum(line.unit_price_paise * line.qty for line in self.lines)
        if subtotal != t.subtotal_paise:
            raise ValueError("the lines do not add up to the subtotal")
        taxable = subtotal + t.packaging_paise
        if tax_for(taxable, t.gst_rate, t.gst_inclusive) != t.tax_paise:
            raise ValueError("the GST does not match the bill")
        total = taxable if t.gst_inclusive else taxable + t.tax_paise
        if total != t.total_paise:
            raise ValueError("the bill does not add up")
        return self


class SavedBill(BaseModel):
    """What POST /orders answers."""

    ref: str
    replay: bool
    placed_at: datetime
    # Prices the menu copy disagrees with, in Railway's own words. The bill is
    # kept either way; this is for the counter to see now, not after the outage.
    warnings: list[str] = []
