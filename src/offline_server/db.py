"""The encrypted local database, and the bill store that lives in it.

Opened once when the server starts. It refuses to open without a key, so the
file on the counter PC is never left unencrypted, and a wrong key stops the
server at start rather than in the middle of a bill.

The tables mirror the live database on Railway. A synced bill becomes, on
Railway, one row in orders, its rows in order_lines and one row in payments
(server/lib/offline-sync.js, storeOfflineBill). The same three tables are here,
with the same names and the same columns for the same facts, so a bill reads
the same on both sides and nothing is lost in translation at sync. The few
columns only this side needs (sync progress, the GST basis the POS used, the
till that made it) sit at the end of orders and are named for what they are.

The live catalogue (menu, tables, bill settings) is kept as the exact snapshot
Railway sends, one row per part, so the copy here can never drift from the
live shape through a mapping of its own.

SqliteBillStore keeps exactly the rules MemoryBillStore keeps (see store.py),
so routes and the sync loop cannot tell the two apart. The difference is that
these bills survive a restart, a crash or a power cut.
"""

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlcipher3

from .schemas import BillLine, BillTotals, OfflineBill
from .store import KITCHEN_STEPS, KitchenStatus, StoredBill, SyncState

# The kitchen's steps as live order statuses. An offline bill is already paid,
# so it starts at placed and, once the kitchen is done, is closed, which is
# also how Railway stores it.
STATUS_OF_STEP = {"new": "placed", "preparing": "preparing", "ready": "ready", "done": "closed"}
STEP_OF_STATUS = {v: k for k, v in STATUS_OF_STEP.items()}
# Order of the statuses, for "only forwards" inside SQL.
STATUS_RANK = "CASE status WHEN 'placed' THEN 0 WHEN 'preparing' THEN 1 WHEN 'ready' THEN 2 ELSE 3 END"

# The live orders, order_lines and payments, trimmed to what an offline bill
# can hold. Columns after "local only" have no live twin.
SCHEMA_V2 = """
CREATE TABLE orders (
  id                   INTEGER PRIMARY KEY,
  code                 TEXT NOT NULL,
  day_key              TEXT NOT NULL,
  channel              TEXT NOT NULL DEFAULT 'counter' CHECK (channel = 'counter'),
  status               TEXT NOT NULL DEFAULT 'placed'
                         CHECK (status IN ('placed', 'preparing', 'ready', 'closed')),
  subtotal_paise       INTEGER NOT NULL,
  discount_paise       INTEGER NOT NULL DEFAULT 0,
  tax_paise            INTEGER NOT NULL,
  total_paise          INTEGER NOT NULL,
  payment_status       TEXT NOT NULL DEFAULT 'paid' CHECK (payment_status = 'paid'),
  payment_method       TEXT NOT NULL CHECK (payment_method IN ('cash', 'upi_counter')),
  paid_at              TEXT NOT NULL,
  packaging_paise      INTEGER NOT NULL DEFAULT 0,
  service_charge_paise INTEGER NOT NULL DEFAULT 0,
  offline_ref          TEXT NOT NULL UNIQUE,
  invoice_no           TEXT NOT NULL,
  invoice_fy           TEXT,
  customer_name        TEXT,
  staff_note           TEXT,
  placed_at            TEXT NOT NULL,
  closed_at            TEXT,
  -- local only
  device               TEXT,
  gst_rate             REAL NOT NULL DEFAULT 0,
  gst_inclusive        INTEGER NOT NULL DEFAULT 0,
  received_at          TEXT NOT NULL,
  sync_state           TEXT NOT NULL DEFAULT 'waiting'
                         CHECK (sync_state IN ('waiting', 'sent', 'rejected')),
  server_order_id      INTEGER,
  reject_reason        TEXT,
  synced_at            TEXT
);
CREATE INDEX idx_orders_sync ON orders(sync_state, placed_at, offline_ref);
CREATE INDEX idx_orders_status ON orders(status, placed_at, offline_ref);

CREATE TABLE order_lines (
  id               INTEGER PRIMARY KEY,
  order_id         INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  variant_id       INTEGER,
  combo_id         INTEGER,
  name_snapshot    TEXT NOT NULL,
  unit_price_paise INTEGER NOT NULL,
  qty              INTEGER NOT NULL CHECK (qty > 0),
  line_total_paise INTEGER NOT NULL,
  addons           TEXT,
  note             TEXT,
  CHECK ((variant_id IS NULL) <> (combo_id IS NULL))
);
CREATE INDEX idx_lines_order ON order_lines(order_id);

CREATE TABLE payments (
  id           INTEGER PRIMARY KEY,
  order_id     INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  method       TEXT NOT NULL,
  amount_paise INTEGER NOT NULL,
  reference    TEXT,
  created_at   TEXT NOT NULL
);
CREATE INDEX idx_payments_order ON payments(order_id);

CREATE TABLE catalog (
  kind        TEXT PRIMARY KEY,
  body        TEXT NOT NULL,
  fetched_at  TEXT NOT NULL
);
"""

IST = timedelta(hours=5, minutes=30)


def _utc(dt: datetime) -> str:
    """One fixed text form for a time, so text order is time order."""
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _day_key(dt: datetime) -> str:
    """The cafe's day in IST, the same as istDayKey() on Railway."""
    return (dt.astimezone(UTC) + IST).date().isoformat()


def _write_bill(db: sqlcipher3.Connection, bill: OfflineBill, received_at: str) -> int | None:
    """Insert one bill as orders + order_lines + payments rows, the way
    storeOfflineBill writes it on Railway. None if the ref was already saved."""
    t = bill.totals
    placed = _utc(bill.placed_at)
    cur = db.execute(
        """INSERT INTO orders (code, day_key, subtotal_paise, tax_paise, total_paise, payment_method, paid_at,
                               packaging_paise, offline_ref, invoice_no, invoice_fy, customer_name, staff_note,
                               placed_at, device, gst_rate, gst_inclusive, received_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(offline_ref) DO NOTHING""",
        (
            f"OF-{bill.ref}",
            _day_key(bill.placed_at),
            t.subtotal_paise,
            t.tax_paise,
            t.total_paise,
            bill.pay_method,
            placed,
            t.packaging_paise,
            bill.ref,
            bill.invoice_no,
            (bill.invoice_no.split("/") + [None])[1],
            bill.customer_name,
            bill.note,
            placed,
            bill.device,
            t.gst_rate,
            1 if t.gst_inclusive else 0,
            received_at,
        ),
    )
    if cur.rowcount != 1:
        return None
    order_id = cur.lastrowid
    db.executemany(
        """INSERT INTO order_lines (order_id, variant_id, combo_id, name_snapshot, unit_price_paise, qty,
                                    line_total_paise, addons, note)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        [
            (
                order_id,
                line.variant_id,
                line.combo_id,
                line.name,
                line.unit_price_paise,
                line.qty,
                line.unit_price_paise * line.qty,
                json.dumps([a.model_dump() for a in line.addons]) if line.addons else None,
                line.note,
            )
            for line in bill.lines
        ],
    )
    db.execute(
        "INSERT INTO payments (order_id, method, amount_paise, reference, created_at) VALUES (?,?,?,?,?)",
        (order_id, bill.pay_method, t.total_paise, f"offline {bill.ref}", received_at),
    )
    return order_id


def _read_bill(db: sqlcipher3.Connection, o: sqlcipher3.Row) -> OfflineBill:
    """Rebuild the bill from its rows, field for field as the POS sent it."""
    lines = db.execute("SELECT * FROM order_lines WHERE order_id = ? ORDER BY id", (o["id"],)).fetchall()
    return OfflineBill(
        ref=o["offline_ref"],
        invoice_no=o["invoice_no"],
        device=o["device"],
        placed_at=datetime.fromisoformat(o["placed_at"]),
        pay_method=o["payment_method"],
        customer_name=o["customer_name"],
        note=o["staff_note"],
        lines=[
            BillLine(
                variant_id=line["variant_id"],
                combo_id=line["combo_id"],
                name=line["name_snapshot"],
                qty=line["qty"],
                unit_price_paise=line["unit_price_paise"],
                addons=json.loads(line["addons"]) if line["addons"] else [],
                note=line["note"],
            )
            for line in lines
        ],
        totals=BillTotals(
            subtotal_paise=o["subtotal_paise"],
            packaging_paise=o["packaging_paise"],
            tax_paise=o["tax_paise"],
            total_paise=o["total_paise"],
            gst_rate=o["gst_rate"],
            gst_inclusive=bool(o["gst_inclusive"]),
        ),
    )


def _stored(db: sqlcipher3.Connection, o: sqlcipher3.Row) -> StoredBill:
    return StoredBill(
        bill=_read_bill(db, o),
        received_at=datetime.fromisoformat(o["received_at"]),
        sync_state=o["sync_state"],
        kitchen_status=STEP_OF_STATUS[o["status"]],
        order_id=o["server_order_id"],
        reject_reason=o["reject_reason"],
        synced_at=datetime.fromisoformat(o["synced_at"]) if o["synced_at"] else None,
    )


def _run_script(db: sqlcipher3.Connection, script: str) -> None:
    """Run several statements one by one. executescript() is avoided on
    purpose: it commits first, which would split an all-or-nothing step."""
    for statement in script.split(";"):
        if statement.strip():
            db.execute(statement)


# ------------------------------------------------------------------ versions
#
# The file on a cafe PC outlives the code that made it. Every change to the
# tables is one numbered step below, run once and in order, and the file
# remembers the last step it took (PRAGMA user_version), so a PC updated from
# any older version arrives at the same tables as a fresh install.


def _v1(db: sqlcipher3.Connection) -> None:
    """The first table: each bill kept whole, as JSON."""
    _run_script(
        db,
        """CREATE TABLE IF NOT EXISTS bills (
             ref TEXT PRIMARY KEY, bill TEXT NOT NULL, placed_at TEXT NOT NULL, received_at TEXT NOT NULL,
             sync_state TEXT NOT NULL DEFAULT 'waiting', kitchen_step INTEGER NOT NULL DEFAULT 0,
             order_id INTEGER, reject_reason TEXT)""",
    )


def _v2(db: sqlcipher3.Connection) -> None:
    """Bills moved into tables shaped like the live orders, order_lines and
    payments, plus the catalogue copy. Every v1 bill is carried across."""
    _run_script(db, SCHEMA_V2)
    for b in db.execute("SELECT * FROM bills").fetchall():
        bill = OfflineBill.model_validate_json(b["bill"])
        order_id = _write_bill(db, bill, b["received_at"])
        status = STATUS_OF_STEP[KITCHEN_STEPS[b["kitchen_step"]]]
        db.execute(
            """UPDATE orders SET status = ?, sync_state = ?, server_order_id = ?, reject_reason = ?,
                                 synced_at = CASE WHEN ? = 'sent' THEN received_at END
               WHERE id = ?""",
            (status, b["sync_state"], b["order_id"], b["reject_reason"], b["sync_state"], order_id),
        )
    db.execute("DROP TABLE bills")


def _v3(db: sqlcipher3.Connection) -> None:
    """The cafe hub: staff sessions, the staff copy, the orders it works on
    and its small named values (hub/store.py)."""
    from .hub.store import SCHEMA_V3

    _run_script(db, SCHEMA_V3)


MIGRATIONS = [_v1, _v2, _v3]
SCHEMA_VERSION = len(MIGRATIONS)


def migrate(db: sqlcipher3.Connection) -> int:
    """Bring the file up to SCHEMA_VERSION. Answers the version it ended on."""
    current = db.execute("PRAGMA user_version").fetchone()[0]
    # A file from before versions were counted already holds the v1 table.
    if current == 0 and db.execute("SELECT 1 FROM sqlite_master WHERE name = 'bills'").fetchone():
        current = 1
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"This database is from a newer offline server (version {current}, this one knows {SCHEMA_VERSION}). "
            "Update the offline server before opening it."
        )
    for version in range(current + 1, SCHEMA_VERSION + 1):
        # One step at a time, each all or nothing, so a power cut mid-update
        # leaves the file at the last finished step.
        db.execute("BEGIN")
        try:
            MIGRATIONS[version - 1](db)
            db.execute(f"PRAGMA user_version = {version}")
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return SCHEMA_VERSION


def open_db(path: str, key: str) -> sqlcipher3.Connection:
    """Open the database file, unlock it with the key, and return the connection."""

    if not key:
        raise RuntimeError("DB_KEY is missing in .env, so the database cannot be opened")
    Path(path).parent.mkdir(parents=True, exist_ok=True)

    # isolation_level=None: every statement is saved the moment it runs, so a
    # bill the server has said yes to is already on disk. Steps that must go
    # together use an explicit BEGIN and COMMIT.
    conn = sqlcipher3.connect(path, check_same_thread=False, isolation_level=None)

    # The key has to come before anything else touches the file. PRAGMA takes
    # no ? placeholders, so any quote inside the key is doubled to keep it a
    # single piece of text.
    safe = key.replace("'", "''")
    conn.execute(f"PRAGMA key = '{safe}'")

    # The first real read. With a wrong key, or a file that is not this
    # database, SQLCipher fails right here.
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlcipher3.DatabaseError as err:
        conn.close()
        raise RuntimeError(
            f"The database at {path} could not be opened with this DB_KEY. "
            "Check the key in .env; a different key cannot read this file."
        ) from err

    # WAL keeps the file safe if the PC loses power mid-write.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlcipher3.Row
    migrate(conn)
    return conn


OLDEST_FIRST = "ORDER BY placed_at, offline_ref"


class SqliteBillStore:
    """Bills in the encrypted database. Survives restarts."""

    def __init__(self, conn: sqlcipher3.Connection) -> None:
        self._db = conn
        # One connection shared by FastAPI's threads and the sync loop, so
        # every read and write takes this lock, the same as the memory store.
        # The hub's store (hub/store.py) shares the connection, so it takes
        # this same lock.
        self._lock = threading.Lock()
        self.conn = conn
        self.lock = self._lock

    def add(self, bill: OfflineBill) -> bool:
        with self._lock:
            # The order, its lines and its payment land together or not at
            # all. The order's INSERT ... ON CONFLICT is what makes a second
            # copy of the same bill change nothing.
            self._db.execute("BEGIN")
            try:
                order_id = _write_bill(self._db, bill, _utc(datetime.now(UTC)))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return order_id is not None

    def get(self, ref: str) -> StoredBill | None:
        with self._lock:
            o = self._db.execute("SELECT * FROM orders WHERE offline_ref = ?", (ref,)).fetchone()
            return _stored(self._db, o) if o else None

    def count(self, state: SyncState) -> int:
        with self._lock:
            return self._db.execute("SELECT count(*) FROM orders WHERE sync_state = ?", (state,)).fetchone()[
                0
            ]

    def waiting(self, limit: int) -> list[OfflineBill]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM orders WHERE sync_state = 'waiting' {OLDEST_FIRST} LIMIT ?", (limit,)
            ).fetchall()
            return [_read_bill(self._db, o) for o in rows]

    def mark_sent(self, ref: str, order_id: int) -> None:
        with self._lock:
            self._db.execute(
                """UPDATE orders SET sync_state = 'sent', server_order_id = ?, reject_reason = NULL, synced_at = ?
                   WHERE offline_ref = ?""",
                (order_id, _utc(datetime.now(UTC)), ref),
            )

    def mark_rejected(self, ref: str, reason: str) -> None:
        with self._lock:
            # A bill Railway already confirmed stays sent, whatever comes later.
            self._db.execute(
                "UPDATE orders SET sync_state = 'rejected', reject_reason = ? "
                "WHERE offline_ref = ? AND sync_state <> 'sent'",
                (reason, ref),
            )

    def rejected(self) -> list[StoredBill]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM orders WHERE sync_state = 'rejected' {OLDEST_FIRST}"
            ).fetchall()
            return [_stored(self._db, o) for o in rows]

    def kitchen_open(self, since: datetime | None = None) -> list[StoredBill]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM orders WHERE status <> 'closed' AND placed_at >= ? {OLDEST_FIRST}",
                (_utc(since) if since else "",),
            ).fetchall()
            return [_stored(self._db, o) for o in rows]

    def set_kitchen_status(self, ref: str, status: KitchenStatus) -> KitchenStatus | None:
        wanted = STATUS_OF_STEP[status]
        rank = KITCHEN_STEPS.index(status)
        with self._lock:
            # Forwards only, decided inside the UPDATE: a tap that would move
            # the bill back simply matches no row.
            self._db.execute(
                f"""UPDATE orders SET status = ?, closed_at = CASE WHEN ? = 'closed' THEN ? ELSE closed_at END
                    WHERE offline_ref = ? AND {STATUS_RANK} < ?""",
                (wanted, wanted, _utc(datetime.now(UTC)), ref, rank),
            )
            o = self._db.execute("SELECT status FROM orders WHERE offline_ref = ?", (ref,)).fetchone()
            return STEP_OF_STATUS[o["status"]] if o else None

    def oldest_waiting(self) -> datetime | None:
        with self._lock:
            o = self._db.execute(
                f"SELECT placed_at FROM orders WHERE sync_state = 'waiting' {OLDEST_FIRST} LIMIT 1"
            ).fetchone()
            return datetime.fromisoformat(o["placed_at"]) if o else None

    def purge_sent(self, before: datetime) -> int:
        with self._lock:
            # Lines and payments go with their order (ON DELETE CASCADE).
            return self._db.execute(
                "DELETE FROM orders WHERE sync_state = 'sent' AND synced_at < ?",
                (_utc(before),),
            ).rowcount

    def requeue(self, ref: str) -> bool:
        with self._lock:
            cur = self._db.execute(
                "UPDATE orders SET sync_state = 'waiting', reject_reason = NULL "
                "WHERE offline_ref = ? AND sync_state = 'rejected'",
                (ref,),
            )
            return cur.rowcount == 1

    def save_catalog(self, kind: str, body: dict, fetched_at: datetime) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO catalog (kind, body, fetched_at) VALUES (?,?,?)
                   ON CONFLICT(kind) DO UPDATE SET body = excluded.body, fetched_at = excluded.fetched_at""",
                (kind, json.dumps(body), _utc(fetched_at)),
            )

    def load_catalog(self, kind: str) -> tuple[dict, datetime] | None:
        with self._lock:
            r = self._db.execute("SELECT body, fetched_at FROM catalog WHERE kind = ?", (kind,)).fetchone()
            return (json.loads(r["body"]), datetime.fromisoformat(r["fetched_at"])) if r else None
