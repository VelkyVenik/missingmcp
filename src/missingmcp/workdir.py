"""Where an account's worker keeps its files. Stdlib only: scripts/revoke.py runs
without the gateway's dependencies."""
from __future__ import annotations
import hashlib
import re

_UNSAFE = re.compile(r"[^A-Za-z0-9_.@-]")


def workdir_name(key: str) -> str:
    """The account's directory name under users/ — unique per account_key, because
    the token file in it is read back into that account's store row. A key with
    any other character is hashed, never sanitized (a+b@x and a_b@x would share a
    directory); the "~" can't occur in a key used verbatim."""
    if _UNSAFE.search(key):
        return "~" + hashlib.sha256(key.encode("utf-8")).hexdigest()
    return key


def legacy_workdir_name(key: str) -> str:
    """The name used until 2026-12-25. Not unique: it can be the current directory
    of another account, so check that before touching it."""
    return _UNSAFE.sub("_", key)
