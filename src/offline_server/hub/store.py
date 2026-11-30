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
                "SELECT staff, source FROM hub_sessions WHERE token_hash = ?", (token_hash(token),)
            ).fetchone()
            if not r:
                return None
            staff = json.loads(r["staff"])
            # An account switched off on live closes its sessions here too,
            # as soon as the staff copy says so.
            s = self._db.execute("SELECT active, role, station, name FROM hub_staff WHERE id = ?", (staff.get("id"),)).fetchone()
            if s is not None:
                if not s["active"] or s["role"] == "waiter":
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

    def mirror_orders(self, orders: list[dict], keep_ids: set[int] | None = None) -> None:
        """Take live's copy of the orders. An order the hub has changed and not
        yet sent back is left alone: the hub's version is the newer one. Live
        orders not in the copy and not kept are dropped unless the hub changed them."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                fresh = set()
                for o in orders:
                    oid = int(o["id"])
                    fresh.add(oid)
                    r = self._db.execute("SELECT dirty FROM hub_orders WHERE id = ?", (oid,)).fetchone()
                    if r is not None and r["dirty"]:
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
                        "SELECT id FROM hub_orders WHERE origin = 'live' AND dirty = 0"
                    ).fetchall():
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
            had = self._db.execute("SELECT origin FROM hub_orders WHERE id = ?", (oid,)).fetchone()
            if had is None:
                self._db.execute(
                    """INSERT INTO hub_orders (id, origin, ref, body, dirty, sync_state, day_key, changed_at)
                       VALUES (?, ?, ?, ?, 1, 'waiting', ?, ?)""",
                    (oid, origin or "hub", ref, json.dumps(order), order.get("day_key"), now_iso()),
                )
            else:
                self._db.execute(
                    """UPDATE hub_orders SET body = ?, dirty = 1, sync_state = 'waiting', sync_error = NULL,
                         day_key = ?, changed_at = ? WHERE id = ?""",
                    (json.dumps(order), order.get("day_key"), now_iso(), oid),
                )

    def waiting_orders(self, limit: int) -> list[dict]:
        with self._lock:
            return [
                dict(r)
                for r in self._db.execute(
                    "SELECT * FROM hub_orders WHERE sync_state = 'waiting' ORDER BY changed_at, id LIMIT ?",
                    (limit,),
                ).fetchall()
            ]

    def mark_order_sent(self, order_id: int, changed_at: str, live_order: dict | None) -> None:
        """Live has the hub's version. If nothing changed here since it was
        sent, live's answer becomes the copy again; otherwise it waits again."""
        with self._lock:
            r = self._db.execute("SELECT changed_at FROM hub_orders WHERE id = ?", (order_id,)).fetchone()
            if r is None:
                return
            if r["changed_at"] != changed_at:
                return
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

    def mark_order_problem(self, order_id: int, state: str, reason: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE hub_orders SET sync_state = ?, sync_error = ? WHERE id = ?", (state, reason, order_id)
            )

    def retry_order(self, order_id: int) -> bool:
        with self._lock:
            cur = self._db.execute(
                "UPDATE hub_orders SET sync_state = 'waiting', sync_error = NULL "
                "WHERE id = ? AND sync_state IN ('conflict', 'rejected')",
                (order_id,),
            )
            return cur.rowcount == 1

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
