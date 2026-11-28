"""The secrets in Windows Credential Manager, against an in-memory stand-in so
the real Credential Manager on this PC is never read or written."""

import keyring
import pytest
from keyring.backend import KeyringBackend

from offline_server import secrets_store
from offline_server.config import Settings


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.saved = {}

    def get_password(self, service, username):
        return self.saved.get((service, username))

    def set_password(self, service, username, password):
        self.saved[(service, username)] = password

    def delete_password(self, service, username):
        self.saved.pop((service, username), None)


@pytest.fixture
def vault():
    previous = keyring.get_keyring()
    fake = MemoryKeyring()
    keyring.set_keyring(fake)
    yield fake
    keyring.set_keyring(previous)


def test_stored_secrets_fill_only_what_env_left_empty(vault):
    secrets_store.set_secret("db_key", "from-vault")
    secrets_store.set_secret("lan_password", "vault-pass")
    config = Settings(_env_file=None, db_key="", lan_password="from-env")
    used = secrets_store.apply_stored_secrets(config)
    assert config.db_key == "from-vault"
    assert config.lan_password == "from-env", "a value set in .env wins"
    assert used == ["db_key"]


def test_status_names_what_is_stored(vault, capsys):
    secrets_store.set_secret("db_key", "x")
    assert secrets_store.secret_command(["status"]) == 0
    out = capsys.readouterr().out
    assert "db_key: stored" in out and "offline_server_key: not stored" in out


def test_a_db_key_is_generated_once_and_never_replaced_by_accident(vault):
    assert secrets_store.secret_command(["set", "db_key", "--generate"]) == 0
    first = secrets_store.get_secret("db_key")
    assert len(first) >= 40
    assert secrets_store.secret_command(["set", "db_key", "--generate"]) == 1
    assert secrets_store.get_secret("db_key") == first
    assert secrets_store.secret_command(["set", "db_key", "--generate", "--replace"]) == 0
    assert secrets_store.get_secret("db_key") != first


def test_only_the_db_key_can_be_generated(vault):
    assert secrets_store.secret_command(["set", "offline_server_key", "--generate"]) == 2
    assert secrets_store.get_secret("offline_server_key") == ""


def test_a_railway_key_too_short_to_be_accepted_is_refused(vault, monkeypatch):
    monkeypatch.setattr(secrets_store.getpass, "getpass", lambda prompt: "short")
    assert secrets_store.secret_command(["set", "offline_server_key"]) == 1
    monkeypatch.setattr(secrets_store.getpass, "getpass", lambda prompt: "x" * 30)
    assert secrets_store.secret_command(["set", "offline_server_key"]) == 0
    assert secrets_store.get_secret("offline_server_key") == "x" * 30


def test_show_prints_a_stored_secret_for_safe_keeping(vault, capsys):
    assert secrets_store.secret_command(["show", "db_key"]) == 1
    secrets_store.set_secret("db_key", "write-me-down")
    assert secrets_store.secret_command(["show", "db_key"]) == 0
    assert "write-me-down" in capsys.readouterr().out


def test_an_unreadable_store_just_means_not_stored(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("no credential store")

    monkeypatch.setattr(secrets_store.keyring, "get_password", broken)
    assert secrets_store.get_secret("db_key") == ""
