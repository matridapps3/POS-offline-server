// Makes pos_bills.json: offline bills priced by the POS's own JavaScript sums.
//
// The arithmetic below is copied from the main repo, and must be re-copied if
// it changes there:
//   POS/src/screens/Billing.jsx      saveOffline()  (the bill and its totals)
//   POS/src/state/offline.jsx        recordBill()   (ref and invoice_no)
//   server/lib/offline-sync.js       taxFor()       (what Railway checks)
// test_schemas.py then proves Python reaches the same paise on every bill,
// including the awkward halves where Python's round() and JS's differ.
//
// Run from offline-server/:  node tests/fixtures/make_pos_bills.mjs

import fs from "node:fs";

const SLABS = [0, 0.05, 0.12, 0.18, 0.28];
let seed = 20261126;
const rand = () => ((seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648);
const pick = (a) => a[Math.floor(rand() * a.length)];
const between = (lo, hi) => lo + Math.floor(rand() * (hi - lo + 1));

// server/lib/offline-sync.js taxFor(), unchanged.
const taxFor = (taxable, rate, inclusive) =>
  !(rate > 0) || taxable <= 0 ? 0 : inclusive ? taxable - Math.round(taxable / (1 + rate)) : Math.round(taxable * rate);

const bills = [];
for (let n = 1; n <= 400; n++) {
  const lines = [];
  for (let i = between(1, 6); i > 0; i--) {
    const combo = rand() < 0.2;
    // Rupee prices with paise, the way the POS holds them, then Math.round(x * 100).
    const rupees = between(5, 900) + pick([0, 0.5, 0.25, 0.99, 0.1]);
    lines.push({
      variant_id: combo ? null : between(1, 300),
      combo_id: combo ? between(1, 40) : null,
      name: `Dish ${between(1, 300)}`,
      qty: between(1, 12),
      unit_price_paise: Math.round(rupees * 100),
      addons: [],
    });
  }
  // Billing.jsx saveOffline(), unchanged.
  const subtotal = lines.reduce((sum, l) => sum + l.unit_price_paise * l.qty, 0);
  const packaging = Math.round(pick([0, 0, 5, 10, 12.5, 20]) * 100);
  const taxable = subtotal + packaging;
  const rate = pick(SLABS);
  const inclusive = rand() < 0.5;
  const tax = !(rate > 0) ? 0 : inclusive ? taxable - Math.round(taxable / (1 + rate)) : Math.round(taxable * rate);
  const total = inclusive ? taxable : taxable + tax;
  if (tax !== taxFor(taxable, rate, inclusive)) throw new Error("POS and server sums disagree");
  // offline.jsx recordBill(): ref and invoice number.
  const seq = n;
  bills.push({
    ref: `K7QX-${seq}`,
    invoice_no: `CTC/26-27/K7QX-${String(seq).padStart(4, "0")}`,
    device: "K7QX",
    placed_at: new Date(Date.UTC(2026, 10, 26, 9, 0, n)).toISOString(),
    pay_method: pick(["cash", "upi_counter"]),
    lines,
    totals: {
      subtotal_paise: subtotal,
      packaging_paise: packaging,
      tax_paise: tax,
      total_paise: total,
      gst_rate: rate,
      gst_inclusive: inclusive,
    },
  });
}

fs.writeFileSync(new URL("./pos_bills.json", import.meta.url), JSON.stringify(bills, null, 1) + "\n");
console.log(`wrote ${bills.length} bills`);
