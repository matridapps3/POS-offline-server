"""Checking a password or PIN against live's stored hash, with no internet.

Live keeps both as scrypt$<salt hex>$<key hex> (SERVER/lib/auth.js,
hashPassword): Node's crypto.scryptSync with its defaults, N=16384, r=8, p=1,
and a 64-byte key. hashlib.scrypt with the same numbers gives the same key, so
a hash copied from live checks here exactly as it does there.
"""

import hashlib
import hmac
import secrets


def verify_password(password: str, stored: str | None) -> bool:
    try:
        scheme, salt_hex, key_hex = str(stored or "").split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(key_hex)
        actual = hashlib.scrypt(
            str(password).encode(), salt=salt, n=16384, r=8, p=1, dklen=len(expected), maxmem=64 * 1024 * 1024
        )
        return hmac.compare_digest(expected, actual)
    except ValueError:
        return False


def hash_password(password: str) -> str:
    """The same format live writes. Only the tests need to make one."""
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(str(password).encode(), salt=salt, n=16384, r=8, p=1, dklen=64, maxmem=64 * 1024 * 1024)
    return f"scrypt${salt.hex()}${key.hex()}"


def new_token() -> str:
    """A session token for a sign-in made at the hub. Marked so live can never
    mistake it for one of its own: "hub_" and 64 hex digits."""
    return "hub_" + secrets.token_hex(32)
