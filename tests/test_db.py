"""The encrypted database itself: the key, restarts, and the app opening it."""

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from offline_server.app import create_app
from offline_server.config import Settings
from offline_server.db import SCHEMA_VERSION, SqliteBillStore, open_db
from offline_server.schemas import OfflineBill

RAW = json.loads((Path(__file__).parent / "fixtures" / "pos_bills.json").read_text())
BILL = OfflineBill.model_validate(RAW[0])


def test_an_empty_key_is_refused_before_any_file_is_made(tmp_path):
    path = tmp_path / "data" / "bills.db"
    with pytest.raises(RuntimeError, match="DB_KEY"):
        open_db(str(path), "")
    assert not path.exists()


def test_the_data_folder_is_made_when_missing(tmp_path):
    path = tmp_path / "new" / "folder" / "bills.db"
    open_db(str(path), "k").close()
    assert path.exists()


def test_the_file_cannot_be_read_without_the_key(tmp_path):
    path = tmp_path / "bills.db"
    conn = open_db(str(path), "right-key")
    SqliteBillStore(conn).add(BILL)
    conn.close()
    # Plain SQLite, no key: the file reads as noise, not a database.
    plain = sqlite3.connect(path)
    with pytest.raises(sqlite3.DatabaseError):
        plain.execute("SELECT count(*) FROM sqlite_master").fetchone()
    plain.close()
    # And the bill's words are nowhere in the file.
    assert BILL.ref.encode() not in path.read_bytes()


def test_a_wrong_key_stops_at_open_with_a_clear_message(tmp_path):
    path = tmp_path / "bills.db"
    open_db(str(path), "right-key").close()
    with pytest.raises(RuntimeError, match="could not be opened with this DB_KEY"):
        open_db(str(path), "wrong-key")


def test_bills_and_their_progress_survive_a_restart(tmp_path):
    path = str(tmp_path / "bills.db")
    conn = open_db(path, "k")
    store = SqliteBillStore(conn)
    store.add(BILL)
    store.set_kitchen_status(BILL.ref, "ready")
    store.mark_sent(BILL.ref, order_id=77)
    conn.close()

    again = SqliteBillStore(open_db(path, "k"))
    row = again.get(BILL.ref)
    assert row.bill == BILL
    assert row.kitchen_status == "ready"
    assert row.sync_state == "sent"
    assert row.order_id == 77
    # Saving it again after the restart is still a repeat, not a second copy.
    assert again.add(BILL) is False


def test_the_real_server_opens_the_database_at_start(tmp_path):
    path = tmp_path / "data" / "offline.db"
    config = Settings(_env_file=None, main_server_url="", db_path=str(path), db_key="k")
    with TestClient(create_app(config)) as c:
        assert c.post("/orders", json=RAW[0]).status_code == 201
        assert c.get("/status").json()["waiting_bills"] == 1
    assert path.exists()
    # Still there for the next start.
    with TestClient(create_app(config)) as c:
        assert c.get("/status").json()["waiting_bills"] == 1


def test_the_server_will_not_start_without_a_key(tmp_path):
    config = Settings(_env_file=None, main_server_url="", db_path=str(tmp_path / "x.db"), db_key="")
    with pytest.raises(RuntimeError, match="DB_KEY"), TestClient(create_app(config)):
        pass


def _live_columns(table: str) -> set[str]:
    """Column names of one table in the live Postgres schema file."""
    import re

    text = (Path(__file__).parents[2] / "server" / "db" / "postgres-schema.sql").read_text()
    body = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", text, re.DOTALL).group(1)
    names = set()
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith(("--", "CHECK", "UNIQUE", "PRIMARY", "FOREIGN", "CONSTRAINT")):
            names.add(line.split()[0])
    return names


@pytest.mark.parametrize("table", ["orders", "order_lines", "payments"])
def test_local_tables_use_live_column_names_for_live_facts(tmp_path, table):
    conn = open_db(str(tmp_path / "bills.db"), "k")
    local = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
    local_only = {
        "device",
        "gst_rate",
        "gst_inclusive",
        "received_at",
        "sync_state",
        "server_order_id",
        "reject_reason",
        "synced_at",
        "created_at",
    }
    live = _live_columns(table)
    # Every column that is not local-only exists, with the same name, on Railway.
    assert set(local) - local_only <= live, set(local) - local_only - live


def test_a_bill_lands_as_order_lines_and_payment_like_on_railway(tmp_path):
    conn = open_db(str(tmp_path / "bills.db"), "k")
    SqliteBillStore(conn).add(BILL)
    o = conn.execute("SELECT * FROM orders").fetchone()
    assert o["offline_ref"] == BILL.ref and o["code"] == f"OF-{BILL.ref}"
    assert o["channel"] == "counter" and o["payment_status"] == "paid" and o["status"] == "placed"
    assert o["total_paise"] == BILL.totals.total_paise
    lines = conn.execute("SELECT * FROM order_lines").fetchall()
    assert len(lines) == len(BILL.lines)
    assert sum(r["line_total_paise"] for r in lines) == BILL.totals.subtotal_paise
    [pay] = conn.execute("SELECT * FROM payments").fetchall()
    assert pay["method"] == BILL.pay_method and pay["amount_paise"] == BILL.totals.total_paise


def test_a_file_from_the_first_version_is_upgraded_with_every_bill_kept(tmp_path):
    import sqlcipher3

    path = str(tmp_path / "old.db")
    # Build a file exactly as the first version left it.
    old = sqlcipher3.connect(path)
    old.execute("PRAGMA key = 'k'")
    old.execute(
        """CREATE TABLE bills (ref TEXT PRIMARY KEY, bill TEXT NOT NULL, placed_at TEXT NOT NULL,
           received_at TEXT NOT NULL, sync_state TEXT NOT NULL DEFAULT 'waiting',
           kitchen_step INTEGER NOT NULL DEFAULT 0, order_id INTEGER, reject_reason TEXT)"""
    )
    second = OfflineBill.model_validate(RAW[1])
    old.execute(
        "INSERT INTO bills VALUES (?,?,?,?,?,?,?,?)",
        (
            BILL.ref,
            BILL.model_dump_json(),
            "2026-11-01T00:00:00+00:00",
            "2026-11-01T00:00:01+00:00",
            "sent",
            2,
            41,
            None,
        ),
    )
    old.execute(
        "INSERT INTO bills VALUES (?,?,?,?,?,?,?,?)",
        (
            second.ref,
            second.model_dump_json(),
            "2026-11-01T00:00:02+00:00",
            "2026-11-01T00:00:03+00:00",
            "waiting",
            0,
            None,
            None,
        ),
    )
    old.commit()
    old.close()

    conn = open_db(path, "k")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'bills'").fetchone() is None
    store = SqliteBillStore(conn)
    first = store.get(BILL.ref)
    assert first.bill == BILL and first.sync_state == "sent" and first.order_id == 41
    assert first.kitchen_status == "ready"
    assert store.get(second.ref).sync_state == "waiting"
    assert [b.ref for b in store.waiting(10)] == [second.ref]


def test_a_file_from_a_newer_server_is_refused(tmp_path):
    path = str(tmp_path / "new.db")
    conn = open_db(path, "k")
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(RuntimeError, match="newer offline server"):
        open_db(path, "k")


def test_a_bill_is_saved_whole_or_not_at_all(tmp_path, monkeypatch):
    from offline_server import db as dbmod

    conn = open_db(str(tmp_path / "bills.db"), "k")
    store = SqliteBillStore(conn)
    real = dbmod._write_bill

    def broken(db, bill, received_at):
        real(db, bill, received_at)
        raise RuntimeError("power cut")

    monkeypatch.setattr(dbmod, "_write_bill", broken)
    with pytest.raises(RuntimeError):
        store.add(BILL)
    monkeypatch.setattr(dbmod, "_write_bill", real)
    for table in ("orders", "order_lines", "payments"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert store.add(BILL) is True
