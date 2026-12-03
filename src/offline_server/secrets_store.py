"""The three secrets, kept in Windows Credential Manager on the counter PC.

The database key, the key Railway knows this server by, and the kitchen
tablet's password should not sit in a text file anyone can open. Windows
Credential Manager keeps them encrypted for the Windows user, and the
installer puts them there. A value set in .env still wins, which keeps
development and the tests exactly as they were.

    offline-server secret set db_key --generate   make and store a new key
    offline-server secret set offline_server_key  paste the value from Railway
    ... secret set offline_server_key --stdin     read it from the input instead
    offline-server secret set lan_password        type the kitchen password
    offline-server secret show db_key             print it, to write down safely
    offline-server secret status                  which ones are stored
"""

import getpass
import secrets
import sys

import keyring

SERVICE = "CTC Offline Server"
NAMES = ("db_key", "offline_server_key", "lan_password")


def get_secret(name: str) -> str:
    """The stored value, or "" when none is stored or the store cannot be read."""
    try:
        return keyring.get_password(SERVICE, name) or ""
    except Exception:  # noqa: BLE001 - a missing store just means "not stored"
        return ""


def set_secret(name: str, value: str) -> None:
    keyring.set_password(SERVICE, name, value)


def apply_stored_secrets(config) -> list[str]:
    """Fill any secret left empty in the settings from Credential Manager.
    Answers which ones came from there. Called only by the real server, never
    by the tests, so a developer's stored secrets cannot leak into a test."""
    used = []
    for name in NAMES:
        if not getattr(config, name):
            value = get_secret(name)
            if value:
                setattr(config, name, value)
                used.append(name)
    return used


def secret_command(args: list[str]) -> int:
    """The `offline-server secret ...` commands. Answers the exit code."""
    if not args or args[0] not in ("set", "show", "status"):
        print(__doc__.split("\n\n", 2)[2])
        return 2
    action = args[0]
    if action == "status":
        for name in NAMES:
            print(f"{name}: {'stored' if get_secret(name) else 'not stored'}")
        return 0
    if len(args) < 2 or args[1] not in NAMES:
        print(f"Name one of: {', '.join(NAMES)}")
        return 2
    name = args[1]
    if action == "show":
        value = get_secret(name)
        if not value:
            print(f"{name} is not stored")
            return 1
        print(value)
        return 0
    # set
    if "--generate" in args:
        if name != "db_key":
            print("Only db_key is generated; the others must match what Railway or the kitchen uses.")
            return 2
        if get_secret("db_key") and "--replace" not in args:
            print("A db_key is already stored. Replacing it makes the existing database unreadable.")
            print("If that is really wanted, add --replace.")
            return 1
        value = secrets.token_urlsafe(32)
    elif "--stdin" in args:
        # Handed over by the installer, which reads it hidden in PowerShell
        # where pasting works (Python's hidden prompt cannot take a paste).
        value = sys.stdin.readline().strip()
    else:
        value = getpass.getpass(f"{name}: ").strip()
    if not value:
        print("Nothing entered, nothing stored.")
        return 1
    if name == "lan_password" and not (value.isascii() and value.isprintable()):
        print("Use plain keyboard letters, digits and symbols: tablets cannot send other characters.")
        return 1
    if name == "offline_server_key" and len(value) < 24:
        print("Railway ignores keys shorter than 24 characters. Use the full value set on Railway.")
        return 1
    if name == "db_key" and not value.isprintable():
        # A stray control character (Ctrl+V in a hidden prompt types one).
        print("That key has a character that cannot be typed. Paste it with a right-click instead.")
        return 1
    if name == "db_key" and not _opens_existing_db(value):
        print("That key does not open the database already on this PC. Check it against the one written down.")
        return 1
    set_secret(name, value)
    print(f"{name} stored in Windows Credential Manager.")
    if name == "db_key":
        print("Write it down somewhere safe now with: offline-server secret show db_key")
        print("Without it the bills in the database can never be read.")
    return 0


if __name__ == "__main__":
    sys.exit(secret_command(sys.argv[1:]))


def _opens_existing_db(key: str) -> bool:
    """True when there is no database yet, or the key opens the one there is."""
    from pathlib import Path

    from .config import settings
    from .db import open_db

    if not Path(settings.db_file).exists():
        return True
    try:
        open_db(settings.db_file, key).close()
        return True
    except Exception:
        return False
