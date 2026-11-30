"""The cafe hub's small parts that the end-to-end run (e2e/hub_e2e.mjs) leans on."""

import io
import json
import sys
from pathlib import Path

from offline_server import secrets_store
from offline_server.hub.engine import allowed
from offline_server.hub.proxy import DROP_REQUEST, DROP_RESPONSE
from offline_server.hub.store import fingerprint

VECTORS = Path(__file__).parent / "vectors"


def test_fingerprint_is_lives_fingerprint():
    """Live compares this value before taking the hub's change to an order; a
    difference of one character would make every such change a clash."""
    for case in json.loads((VECTORS / "fingerprint.json").read_text(encoding="utf-8")):
        assert fingerprint(case["order"]) == case["print"]


def test_roles_follow_live():
    assert allowed({"role": "owner"}, "kitchen")
    assert allowed({"role": "manager"}, "counter")
    assert not allowed({"role": "counter"}, "manager")
    assert allowed({"role": "kitchen"}, "counter", "kitchen")
    assert not allowed({"role": "kitchen"}, "counter")
    assert not allowed({"role": "counter"}, "kitchen")
    assert not allowed(None, "counter")


def test_no_cookie_or_origin_crosses_the_hub():
    """A login cookie passed along would let one person's sign-in act for
    another; the browser's Origin names a page live does not know."""
    assert {"cookie", "origin"} <= DROP_REQUEST
    assert "set-cookie" in DROP_RESPONSE


def test_key_can_be_handed_over_on_stdin(monkeypatch):
    kept = {}
    monkeypatch.setattr(secrets_store, "set_secret", lambda n, v: kept.__setitem__(n, v))
    monkeypatch.setattr(secrets_store, "get_secret", lambda n: kept.get(n, ""))
    monkeypatch.setattr(sys, "stdin", io.StringIO("  abcdefghijklmnopqrstuvwxyz0123456789  \n"))
    assert secrets_store.secret_command(["set", "offline_server_key", "--stdin"]) == 0
    assert kept["offline_server_key"] == "abcdefghijklmnopqrstuvwxyz0123456789"
    monkeypatch.setattr(sys, "stdin", io.StringIO("short\n"))
    assert secrets_store.secret_command(["set", "offline_server_key", "--stdin"]) == 1
