"""What the cafe hub keeps, in the same encrypted database as the bills.

  hub_sessions  staff logins the hub has seen, so a till signed in while the
                internet was up stays signed in when it drops. Only a hash of
                each token is kept, never the token itself.
  hub_staff     the staff accounts copied from live, password and PIN hashes
                included, so someone can still sign in or approve during an
                outage. Copied, never edited here.
  hub_orders    every order the cafe is working on, each kept whole in the
                exact shape live hands the POS. Orders copied from live are
                replaced by each fresh copy until the hub changes one during
                an outage; from then on it is the hub's to send back.
  hub_meta      small named values: counters, the tables, the settings, the
                open cash drawer.

The order shape is live's own (lib/orders.js, hydrateMany), stored as JSON
rather than spread over columns, so whatever field live adds next reaches the
POS through the hub without a change here.
"""

import hashlib
import json
import threading
from datetime import UTC, datetime
from typing import Any

import sqlcipher3

SCHEMA_V3 = """
CREATE TABLE hub_sessions (
  token_hash  TEXT PRIMARY KEY,
  staff       TEXT NOT NULL,
  source      TEXT NOT NULL CHECK (source IN ('live', 'hub')),
  seen_at     TEXT NOT NULL
);
CREATE TABLE hub_staff (
  id             INTEGER PRIMARY KEY,
  username       TEXT NOT NULL,
  name           TEXT NOT NULL,
  role           TEXT NOT NULL,
  station        TEXT,
  active         INTEGER NOT NULL DEFAULT 1,
  password_hash  TEXT,
  pin_hash       TEXT
);
CREATE TABLE hub_orders (
  id           INTEGER PRIMARY KEY,
  origin       TEXT NOT NULL CHECK (origin IN ('live', 'hub')),
  ref          TEXT UNIQUE,
  body         TEXT NOT NULL,
  base         TEXT,
  dirty        INTEGER NOT NULL DEFAULT 0,
  sync_state   TEXT NOT NULL DEFAULT 'clean'
                 CHECK (sync_state IN ('clean', 'waiting', 'sent', 'conflict', 'rejected')),
  sync_error   TEXT,
  live_id      INTEGER,
  day_key      TEXT,
  changed_at   TEXT NOT NULL
);
CREATE INDEX idx_hub_orders_sync ON hub_orders(sync_state, changed_at);
CREATE INDEX idx_hub_orders_day ON hub_orders(day_key);
CREATE TABLE hub_meta (
  key    TEXT PRIMARY KEY,
  value  TEXT NOT NULL
)
"""

# Orders made by the hub get ids far above any live id, so the POS can never
# mix one up with a live order while both are on screen.
HUB_ID_BASE = 900_000_000

# How long a sign-in lasts, as on live (lib/auth.js, 30 days).
SESSION_DAYS = 30


def now_iso() -> str:
    """Live's own time format: ISO 8601 in UTC with milliseconds and a Z."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def fingerprint(order: dict) -> str:
    """What live must still look like for the hub's changes to apply cleanly:
    the status, the money and the lines. Live works out the same value before
    it takes the hub's version (lib/hub-sync.js, orderFingerprint)."""
    def text(v: Any) -> str:
        # String(v) in JavaScript, which writes a missing value as "null".
        return "null" if v is None else str(v)

    lines = sorted(
        (int(line.get("id") or 0), int(line.get("qty") or 0), int(line.get("line_total_paise") or 0))
        for line in order.get("lines") or []
    )
    parts = [
        text(order.get("status")),
        text(order.get("payment_status")),
        str(int(order.get("total_paise") or 0)),
        str(int(order.get("amount_paid_paise") or 0)),
        text(order.get("table_id")),
        ";".join(f"{i}:{q}:{t}" for i, q, t in lines),
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


def paid_total(order: dict) -> int:
    """What has been paid on an order: live's figure, plus what the hub took."""
    base = order.get("hub_base_paid")
    if base is None:
        base = int(order.get("amount_paid_paise") or 0) if not order.get("hub_payments") else 0
    return int(base) + sum(int(p.get("amount_paise") or 0) for p in order.get("hub_payments") or [])


def order_sig(order: dict) -> str:
    """An order told apart by what it holds, not by its ids: the status, the
    money and the lines. Used to recognise which version of an order the hub
    sent is the one live has."""
    lines = sorted(
        f"{line.get('name_snapshot')}:{int(line.get('qty') or 0)}:{int(line.get('line_total_paise') or 0)}"
        for line in order.get("lines") or []
    )
    return "|".join(
        [
            str(order.get("status")),
            str(order.get("payment_status")),
            str(int(order.get("total_paise") or 0)),
            str(paid_total(order)),
            str(order.get("table_id")),
            ";".join(lines),
        ]
    )


# The order fields live writes from a hub change (lib/hub-sync.js, ORDER_FIELDS),
# plus the ready stations. Only the ones the hub actually changed are sent as
# changed, so a field changed on live meanwhile is not put back.
CHANGE_FIELDS = (
    "status", "payment_status", "payment_method", "paid_at", "closed_at", "accepted_at", "ready_at",
    "cancel_reason", "table_id", "is_tab", "opened_by_staff_id", "served_by_staff_id", "staff_note",
    "customer_name", "subtotal_paise", "discount_paise", "tax_paise", "total_paise", "packaging_paise",
    "service_charge_paise", "ready_stations",
)

# How many sends of one order are remembered, newest last.
ATTEMPTS_KEPT = 12


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    if a in (None, "", []) and b in (None, "", []):
        return True
    return a == b


def changed_fields(base: dict, now: dict) -> list[str]:
    return [f for f in CHANGE_FIELDS if not _same(base.get(f), now.get(f))]


def rebase(body: dict, attempt: dict, live_order: dict) -> dict | None:
    """The hub's newer version of an order, rewritten as a change to the
    version live already holds (one of the versions the hub sent earlier).

    Lines live already stored get live's ids, so they are not added twice;
    money, removals and log entries already sent are left out, so they are
    not recorded twice. None when live's lines cannot be matched up."""
    live_id = int(live_order["id"])
    live_lines = sorted(live_order.get("lines") or [], key=lambda line: int(line.get("id") or 0))
    sent = attempt.get("lines") or []
    existing = {int(i) for i, new in sent if not new}
    sent_new = [int(i) for i, new in sent if new]
    added_on_live = [int(line["id"]) for line in live_lines if int(line.get("id") or 0) not in existing]
    if len(sent_new) != len(added_on_live):
        return None
    ids = dict(zip(sent_new, added_on_live, strict=True))
    lines = []
    for line in body.get("lines") or []:
        line = {**line, "order_id": live_id}
        if line.get("hub_new") and int(line.get("id") or 0) in ids:
            line["id"] = ids[int(line["id"])]
            line.pop("hub_new", None)
        lines.append(line)
    # Two lines ending up as one would double a dish or drop one: not a
    # match after all, so it goes to a person as a clash instead.
    if len({int(x.get("id") or 0) for x in lines}) != len(lines):
        return None
    voids = []
    for v in (body.get("hub_voids") or [])[int(attempt.get("n_void") or 0):]:
        v = dict(v)
        if isinstance(v.get("line_id"), int) and v["line_id"] in ids:
            v["line_id"] = ids[v["line_id"]]
        voids.append(v)
    out = {
        **body,
        "id": live_id,
        "lines": lines,
        "hub_payments": list((body.get("hub_payments") or [])[int(attempt.get("n_pay") or 0):]),
        "hub_voids": voids,
        "hub_log": list((body.get("hub_log") or [])[int(attempt.get("n_log") or 0):]),
        "hub_base_paid": int(live_order.get("amount_paid_paise") or 0),
    }
    if live_order.get("invoice_no"):
        out["invoice_no"] = live_order["invoice_no"]
        out["invoice_fy"] = live_order.get("invoice_fy")
    if live_order.get("hub_paid_by_method"):
        out["hub_paid_by_method"] = live_order["hub_paid_by_method"]
    return out


class HubStore:
    def __init__(self, conn: sqlcipher3.Connection, lock: threading.Lock) -> None:
        self._db = conn
        # The bill store's lock: one connection, one lock, whoever uses it.
        self._lock = lock

    # ------------------------------------------------------------- meta

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            r = self._db.execute("SELECT value FROM hub_meta WHERE key = ?", (key,)).fetchone()
            return json.loads(r["value"]) if r else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self._set_meta(key, value)

    def _set_meta(self, key: str, value: Any) -> None:
        self._db.execute(
            "INSERT INTO hub_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    def next_counter(self, key: str, start: int = 0) -> int:
        """The next number in a named series, taken and saved in one step."""
        with self._lock:
            r = self._db.execute("SELECT value FROM hub_meta WHERE key = ?", (key,)).fetchone()
            n = (json.loads(r["value"]) if r else start) + 1
            self._set_meta(key, n)
            return n

    def next_ref_seq(self) -> int:
        """The next HUB-n reference number, never below the highest live holds,
        so a hub whose counter was lost never reuses an old order's number."""
        floor = int(self.get_meta("state:hub_ref_last") or 0)
        with self._lock:
            r = self._db.execute("SELECT value FROM hub_meta WHERE key = 'ref'").fetchone()
            n = max(json.loads(r["value"]) if r else 0, floor) + 1
            self._set_meta("ref", n)
            return n

    # ------------------------------------------------------------- sessions

    def remember_session(self, token: str, staff: dict, source: str) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO hub_sessions (token_hash, staff, source, seen_at) VALUES (?,?,?,?)
                   ON CONFLICT(token_hash) DO UPDATE SET staff = excluded.staff, seen_at = excluded.seen_at""",
                (token_hash(token), json.dumps(staff), source, now_iso()),
            )

    def session(self, token: str | None) -> dict | None:
        """The staff a token belongs to, with "source" (live or hub), or None."""
        if not token:
            return None
        with self._lock:
            r = self._db.execute(
                "SELECT staff, source, seen_at FROM hub_sessions WHERE token_hash = ?", (token_hash(token),)
            ).fetchone()
            if not r:
                return None
            # A sign-in not seen for as long as live keeps one is over here too.
            try:
                seen = datetime.fromisoformat(str(r["seen_at"]).replace("Z", "+00:00"))
                if (datetime.now(UTC) - seen).days >= SESSION_DAYS:
                    return None
            except ValueError:
                return None
            staff = json.loads(r["staff"])
            if staff.get("role") in ("waiter", "rider"):
                return None
            # An account switched off on live closes its sessions here too,
            # as soon as the staff copy says so.
            s = self._db.execute("SELECT active, role, station, name FROM hub_staff WHERE id = ?", (staff.get("id"),)).fetchone()
            if s is not None:
                if not s["active"] or s["role"] in ("waiter", "rider"):
                    return None
                staff = {**staff, "role": s["role"], "name": s["name"],
                         "station": s["station"] if s["role"] == "kitchen" else None}
            return {**staff, "_source": r["source"]}

    def forget_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._db.execute("DELETE FROM hub_sessions WHERE token_hash = ?", (token_hash(token),))

    def hub_sessions(self) -> int:
        with self._lock:
            return self._db.execute("SELECT count(*) FROM hub_sessions WHERE source = 'hub'").fetchone()[0]

    # ------------------------------------------------------------- staff

    def replace_staff(self, rows: list[dict]) -> None:
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute("DELETE FROM hub_staff")
                self._db.executemany(
                    """INSERT INTO hub_staff (id, username, name, role, station, active, password_hash, pin_hash)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    [
                        (
                            r["id"],
                            r["username"],
                            r.get("name") or r["username"],
                            r["role"],
                            r.get("station"),
                            1 if r.get("active", 1) else 0,
                            r.get("password_hash"),
                            r.get("pin_hash"),
                        )
                        for r in rows
                    ],
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def staff_by_username(self, username: str) -> dict | None:
        with self._lock:
            r = self._db.execute(
                "SELECT * FROM hub_staff WHERE username = ? AND active = 1", (username,)
            ).fetchone()
            return dict(r) if r else None

    def staff_by_id(self, staff_id: int) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM hub_staff WHERE id = ?", (staff_id,)).fetchone()
            return dict(r) if r else None

    def all_staff(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM hub_staff ORDER BY name, id").fetchall()]

    # ------------------------------------------------------------- orders

    def mirror_orders(self, orders: list[dict], keep_ids: set[int] | None = None,
                      older_than: str | None = None) -> None:
        """Take live's copy of the orders. An order the hub has changed and not
        yet sent back is left alone: the hub's version is the newer one. Live
        orders not in the copy and not kept are dropped unless the hub changed them.

        older_than: when the copy was asked for. An order the hub learned from
        a live answer after that moment is newer than this copy and is kept."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                fresh = set()
                for o in orders:
                    oid = int(o["id"])
                    fresh.add(oid)
                    r = self._db.execute("SELECT dirty, changed_at FROM hub_orders WHERE id = ?", (oid,)).fetchone()
                    if r is not None and r["dirty"]:
                        continue
                    if r is not None and older_than and r["changed_at"] > older_than:
                        continue
                    self._db.execute(
                        """INSERT INTO hub_orders (id, origin, body, base, dirty, sync_state, live_id, day_key, changed_at)
                           VALUES (?, 'live', ?, ?, 0, 'clean', ?, ?, ?)
                           ON CONFLICT(id) DO UPDATE SET body = excluded.body, base = excluded.base,
                             day_key = excluded.day_key, changed_at = excluded.changed_at
                           WHERE hub_orders.dirty = 0""",
                        (oid, json.dumps(o), fingerprint(o), oid, o.get("day_key"), now_iso()),
                    )
                if keep_ids is not None:
                    keep = fresh | keep_ids
                    for r in self._db.execute(
                        "SELECT id, changed_at FROM hub_orders WHERE origin = 'live' AND dirty = 0"
                    ).fetchall():
                        if older_than and r["changed_at"] > older_than:
                            continue
                        if r["id"] not in keep:
                            self._db.execute("DELETE FROM hub_orders WHERE id = ?", (r["id"],))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def learn_order(self, order: dict) -> None:
        """One order seen going past in a live answer, kept straight away."""
        if not isinstance(order, dict) or not isinstance(order.get("id"), int):
            return
        self.mirror_orders([order])

    def order(self, order_id: int) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT body FROM hub_orders WHERE id = ?", (order_id,)).fetchone()
            return json.loads(r["body"]) if r else None

    def order_row(self, order_id: int) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM hub_orders WHERE id = ?", (order_id,)).fetchone()
            return dict(r) if r else None

    def orders(self, day_key: str | None = None) -> list[dict]:
        with self._lock:
            if day_key:
                rows = self._db.execute(
                    "SELECT body FROM hub_orders WHERE day_key = ? ORDER BY id", (day_key,)
                ).fetchall()
            else:
                rows = self._db.execute("SELECT body FROM hub_orders ORDER BY id").fetchall()
            return [json.loads(r["body"]) for r in rows]

    def save_order(self, order: dict, *, origin: str | None = None, ref: str | None = None) -> None:
        """Keep the hub's change to an order and queue it for live."""
        with self._lock:
            oid = int(order["id"])
            had = self._db.execute("SELECT origin, dirty, body FROM hub_orders WHERE id = ?", (oid,)).fetchone()
            if had is None:
                self._db.execute(
                    """INSERT INTO hub_orders (id, origin, ref, body, dirty, sync_state, day_key, changed_at)
                       VALUES (?, ?, ?, ?, 1, 'waiting', ?, ?)""",
                    (oid, origin or "hub", ref, json.dumps(order), order.get("day_key"), now_iso()),
                )
            else:
                if had["origin"] == "live" and not had["dirty"]:
                    # Live's copy as it was before the hub's first change, so
                    # the hub can later say which fields it changed.
                    self._set_meta(f"orig:{oid}", json.loads(had["body"]))
                self._db.execute(
                    """UPDATE hub_orders SET body = ?, dirty = 1, sync_state = 'waiting', sync_error = NULL,
                         day_key = ?, changed_at = ? WHERE id = ?""",
                    (json.dumps(order), order.get("day_key"), now_iso(), oid),
                )

    def unsent_bodies(self) -> list[dict]:
        """Every order with a hub change live has not taken yet (waiting, or
        set aside for a person), for counting what the hub sold meanwhile."""
        with self._lock:
            return [
                json.loads(r["body"])
                for r in self._db.execute("SELECT body FROM hub_orders WHERE dirty = 1").fetchall()
            ]

    def waiting_orders(self, limit: int) -> list[dict]:
        with self._lock:
            return [
                dict(r)
                for r in self._db.execute(
                    "SELECT * FROM hub_orders WHERE sync_state = 'waiting' ORDER BY changed_at, id LIMIT ?",
                    (limit,),
                ).fetchall()
            ]

    # ------------------------------------------------------------- sending

    def record_attempt(self, order_id: int, body: dict) -> None:
        """Remember what one send of an order held, before it goes. If its
        answer is lost and the order changes before it is sent again, live
        answers with the version it stored, and this is how the hub tells
        which one that was and what it changed since."""
        entry = {
            "sig": order_sig(body),
            "lines": [[int(line.get("id") or 0), bool(line.get("hub_new"))] for line in body.get("lines") or []],
            "n_pay": len(body.get("hub_payments") or []),
            "n_void": len(body.get("hub_voids") or []),
            "n_log": len(body.get("hub_log") or []),
        }
        with self._lock:
            r = self._db.execute("SELECT value FROM hub_meta WHERE key = ?", (f"sent:{order_id}",)).fetchone()
            attempts = json.loads(r["value"]) if r else []
            if not attempts or attempts[-1] != entry:
                attempts.append(entry)
            self._set_meta(f"sent:{order_id}", attempts[-ATTEMPTS_KEPT:])

    def _forget_sending(self, order_id: int) -> None:
        for key in (f"sent:{order_id}", f"tries:{order_id}", f"orig:{order_id}", f"conflict_live:{order_id}"):
            self._db.execute("DELETE FROM hub_meta WHERE key = ?", (key,))

    def note_retry(self, order_id: int) -> int:
        """One more "try again later" from live for this order; how many in a row."""
        return self.next_counter(f"tries:{order_id}")

    def change_entry_fields(self, order_id: int, body: dict) -> list[str] | None:
        """The fields the hub changed on a live order, or None when it cannot tell."""
        base = self.get_meta(f"orig:{order_id}")
        return changed_fields(base, body) if isinstance(base, dict) else None

    def renumber_order(self, order_id: int, ref: str) -> None:
        """A hub order whose reference live already has for another order."""
        with self._lock:
            r = self._db.execute("SELECT body FROM hub_orders WHERE id = ?", (order_id,)).fetchone()
            if r is None:
                return
            body = json.loads(r["body"])
            body["offline_ref"] = ref
            self._db.execute(
                "UPDATE hub_orders SET ref = ?, body = ?, sync_state = 'waiting', sync_error = NULL WHERE id = ?",
                (ref, json.dumps(body), order_id),
            )
            self._db.execute("DELETE FROM hub_meta WHERE key = ?", (f"sent:{order_id}",))

    def discard_order(self, order_id: int) -> bool:
        """Drop the hub's version of a live order that clashed or was refused:
        live's copy comes back with the next refresh. An order made at the hub
        exists nowhere else, so it is never dropped this way."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM hub_orders WHERE id = ? AND origin = 'live' AND sync_state IN ('conflict', 'rejected')",
                (order_id,),
            )
            if cur.rowcount == 1:
                self._forget_sending(order_id)
                return True
            return False

    def mark_order_sent(self, order_id: int, changed_at: str, live_order: dict | None,
                        sent_body: dict | None = None) -> None:
        """Live has the hub's version. If nothing changed here since it was
        sent, live's answer becomes the copy again. If the hub changed it
        since, or live answered with an earlier version it already had (an
        answer that was lost), the hub's version is rewritten as a change to
        live's and waits to go again: nothing done at the hub is dropped."""
        with self._lock:
            r = self._db.execute("SELECT * FROM hub_orders WHERE id = ?", (order_id,)).fetchone()
            if r is None:
                return
            if not (live_order and isinstance(live_order.get("id"), int)):
                if r["changed_at"] == changed_at:
                    self._db.execute(
                        "UPDATE hub_orders SET dirty = 0, sync_state = 'sent', sync_error = NULL WHERE id = ?",
                        (order_id,),
                    )
                    self._forget_sending(order_id)
                return
            live_sig = order_sig(live_order)
            unchanged = r["changed_at"] == changed_at
            if not (unchanged and sent_body is not None and order_sig(sent_body) == live_sig):
                if self._rebase_locked(r, live_order, live_sig):
                    return
                if unchanged and sent_body is None:
                    pass  # an older caller: fall through to taking live's copy
                else:
                    self._db.execute(
                        "UPDATE hub_orders SET sync_state = 'conflict', sync_error = ? WHERE id = ?",
                        ("Live holds a different version of this order than the counter PC sent", order_id),
                    )
                    return
            self._forget_sending(order_id)
            if live_order and isinstance(live_order.get("id"), int):
                live_id = live_order["id"]
                if live_id != order_id:
                    # A hub order now has its live id: the hub copy is replaced
                    # by live's, under live's id.
                    self._db.execute("DELETE FROM hub_orders WHERE id = ?", (order_id,))
                    self._db.execute("DELETE FROM hub_orders WHERE id = ?", (live_id,))
                    self._db.execute(
                        """INSERT INTO hub_orders (id, origin, body, base, dirty, sync_state, live_id, day_key, changed_at)
                           VALUES (?, 'live', ?, ?, 0, 'clean', ?, ?, ?)""",
                        (live_id, json.dumps(live_order), fingerprint(live_order), live_id,
                         live_order.get("day_key"), now_iso()),
                    )
                    self._set_meta(f"moved:{order_id}", live_id)
                    return
                self._db.execute(
                    """UPDATE hub_orders SET body = ?, base = ?, dirty = 0, sync_state = 'clean', sync_error = NULL,
                         changed_at = ? WHERE id = ?""",
                    (json.dumps(live_order), fingerprint(live_order), now_iso(), order_id),
                )
            else:
                self._db.execute(
                    "UPDATE hub_orders SET dirty = 0, sync_state = 'sent', sync_error = NULL WHERE id = ?",
                    (order_id,),
                )

    def _rebase_locked(self, row, live_order: dict, live_sig: str) -> bool:
        """Turn the hub's current version into a change on top of the version
        live holds. False when live's version is not one the hub sent."""
        order_id = int(row["id"])
        r = self._db.execute("SELECT value FROM hub_meta WHERE key = ?", (f"sent:{order_id}",)).fetchone()
        attempts = json.loads(r["value"]) if r else []
        match = next((a for a in reversed(attempts) if a.get("sig") == live_sig), None)
        if match is None:
            return False
        body = rebase(json.loads(row["body"]), match, live_order)
        if body is None:
            return False
        live_id = int(live_order["id"])
        self._forget_sending(order_id)
        if live_id != order_id:
            self._db.execute("DELETE FROM hub_orders WHERE id = ?", (live_id,))
        self._db.execute("DELETE FROM hub_orders WHERE id = ?", (order_id,))
        self._db.execute(
            """INSERT INTO hub_orders (id, origin, ref, body, base, dirty, sync_state, live_id, day_key, changed_at)
               VALUES (?, 'live', NULL, ?, ?, 1, 'waiting', ?, ?, ?)""",
            (live_id, json.dumps(body), fingerprint(live_order), live_id, body.get("day_key"), now_iso()),
        )
        self._set_meta(f"orig:{live_id}", live_order)
        if live_id != order_id:
            self._set_meta(f"moved:{order_id}", live_id)
        return True

    def mark_order_problem(self, order_id: int, state: str, reason: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE hub_orders SET sync_state = ?, sync_error = ? WHERE id = ?", (state, reason, order_id)
            )

    def retry_order(self, order_id: int) -> bool:
        """Send a refused or clashed order again. A clash goes again on top of
        live's current copy (what live answered with), so this time the
        counter PC's change is applied over whatever live changed meanwhile:
        the owner's decision, made on the status screen."""
        with self._lock:
            r = self._db.execute(
                "SELECT sync_state FROM hub_orders WHERE id = ? AND sync_state IN ('conflict', 'rejected')",
                (order_id,),
            ).fetchone()
            if r is None:
                return False
            base = None
            if r["sync_state"] == "conflict":
                m = self._db.execute("SELECT value FROM hub_meta WHERE key = ?", (f"conflict_live:{order_id}",)).fetchone()
                live_copy = json.loads(m["value"]) if m else None
                if isinstance(live_copy, dict):
                    base = fingerprint(live_copy)
            if base is not None:
                self._db.execute(
                    "UPDATE hub_orders SET sync_state = 'waiting', sync_error = NULL, base = ? WHERE id = ?",
                    (base, order_id),
                )
            else:
                self._db.execute(
                    "UPDATE hub_orders SET sync_state = 'waiting', sync_error = NULL WHERE id = ?", (order_id,)
                )
            for key in (f"tries:{order_id}", f"conflict_live:{order_id}"):
                self._db.execute("DELETE FROM hub_meta WHERE key = ?", (key,))
            return True

    def problem_orders(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "id": r["id"],
                    "origin": r["origin"],
                    "state": r["sync_state"],
                    "reason": r["sync_error"],
                    "code": json.loads(r["body"]).get("code"),
                    "invoice_no": json.loads(r["body"]).get("invoice_no"),
                    "total_paise": json.loads(r["body"]).get("total_paise"),
                }
                for r in self._db.execute(
                    "SELECT * FROM hub_orders WHERE sync_state IN ('conflict', 'rejected') ORDER BY changed_at"
                ).fetchall()
            ]

    def count_orders(self, state: str) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT count(*) FROM hub_orders WHERE sync_state = ?", (state,)
            ).fetchone()[0]

    def purge_old(self, before_day: str) -> int:
        """Clean copies from earlier days are dropped; anything not yet back on
        live is kept whatever its age."""
        with self._lock:
            return self._db.execute(
                "DELETE FROM hub_orders WHERE dirty = 0 AND sync_state IN ('clean', 'sent') AND day_key < ?",
                (before_day,),
            ).rowcount
