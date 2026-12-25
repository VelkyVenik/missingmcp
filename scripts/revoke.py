#!/usr/bin/env python3
"""Revoke MCP gateway access tokens — a kill-switch for a leaked/lost token.

Usage:
  python scripts/revoke.py --list                      # accounts + token counts
  python scripts/revoke.py --account me@x.cz           # ALL garmin tokens for an account
  python scripts/revoke.py --account rohlik:me@x.cz    # adapter-scoped
  python scripts/revoke.py --account me@x.cz --purge   # + delete everything stored for it
  python scripts/revoke.py --account whoop:me@x.cz --purge   # + revoke the grant AT WHOOP first
  python scripts/revoke.py --device ab12cd34           # one device, by token-hash prefix
                                                       #   (prefixes shown by status.py)

Revoking tokens only logs devices out; the account's stored service tokens are
left intact, so the user simply re-authenticates in Claude. --purge also deletes
everything stored for the account (a GDPR deletion): the encrypted account row,
pending sign-in codes, usage metrics and the worker's token directory. Data tied
to the email alone (newsletter signup, suggestions, mail campaign rows, donor
email) goes too, unless the email still has an account on another connector.
Backups and logs keep their copies until they expire. The running
gateway re-checks the DB on every request, so revocation takes effect immediately.

WHOOP: a --purge first revokes the member's grant at WHOOP (DELETE
/v2/user/access), which frees their slot under the app tier's member cap
(WHOOP_MEMBER_CAP). Deleting only our row would leave the slot occupied while the
gate and `mmcp report` stop counting it. If WHOOP doesn't confirm, nothing is
purged (the tokens are still revoked) — rerun, or pass --keep-whoop-grant to
purge locally anyway. This path imports the gateway package and reads the
gateway's env (GATEWAY_SECRET, WHOOP_CLIENT_ID/SECRET), so run it inside the
gateway container.

DB path resolves like status.py: $DB_PATH, $DATA_DIR/gateway.db, /data, ./.localdata.
In Docker:  docker compose exec gateway python /app/scripts/revoke.py --account <email>
On hydra (/opt/missingmcp): docker compose exec gateway python3 /app/scripts/revoke.py --account <email>
"""
from __future__ import annotations
import argparse
import json
import os
import secrets
import shutil
import sqlite3
import sys
import urllib.request

DEFAULT_ADAPTER = "garmin"


def posthog_event(event: str, distinct_id: str, props: dict) -> None:
    """Best-effort one-shot capture (stdlib only — this script stays
    dependency-free). Silent no-op without POSTHOG_API_KEY or on any error:
    revocation must never be blocked by telemetry."""
    key = os.environ.get("POSTHOG_API_KEY", "")
    if not key:
        return
    host = os.environ.get("POSTHOG_HOST", "https://eu.i.posthog.com").rstrip("/")
    payload = json.dumps({"api_key": key, "event": event,
                          "distinct_id": distinct_id, "properties": props}).encode()
    req = urllib.request.Request(f"{host}/i/v0/e/", data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=5).close()
    except Exception:  # noqa: BLE001
        pass


def resolve_db() -> str:
    if os.environ.get("DB_PATH"):
        return os.environ["DB_PATH"]
    if os.environ.get("DATA_DIR"):
        return os.path.join(os.environ["DATA_DIR"], "gateway.db")
    for cand in ("/data/gateway.db", "./.localdata/gateway.db"):
        if os.path.exists(cand):
            return cand
    return "/data/gateway.db"


def parse_account(value: str) -> tuple[str, str]:
    """'rohlik:me@x.cz' -> ('rohlik', 'me@x.cz'); a bare key defaults to garmin.
    Keys are stored lowercased (oauth._finish), so normalize here too."""
    adapter, sep, key = value.partition(":")
    if not sep:
        return DEFAULT_ADAPTER, adapter.strip().lower()
    return adapter.strip().lower(), key.strip().lower()


def purge_worker_dirs(conn, data_dir: str, key: str) -> str:
    """Remove the plaintext token files the garmin worker used, including a
    directory left under the pre-2026-12-25 name. Returns what was done."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
    from missingmcp.workdir import legacy_workdir_name, workdir_name
    names = {workdir_name(key)}
    legacy = legacy_workdir_name(key)
    users = os.path.join(data_dir, "users")
    note = ""
    # a+b@x used to live in a_b@x, together with a!b@x and a_b@x itself: while any
    # of those has an account, the files there may be theirs.
    if not any(legacy_workdir_name(r["account_key"]) == legacy for r in conn.execute(
            "SELECT account_key FROM accounts WHERE adapter='garmin'")):
        names.add(legacy)
    elif legacy not in names and os.path.isdir(os.path.join(users, legacy)):
        note = f" Kept users/{legacy}: another account may own it, check by hand."
    removed = 0
    for name in names:
        path = os.path.join(users, name)
        # Never users/ itself or anything outside it, whatever was typed as the key.
        if os.path.dirname(os.path.realpath(path)) == os.path.realpath(users) and os.path.isdir(path):
            shutil.rmtree(path)
            removed += 1
    return f" Removed {removed} worker token directory(ies).{note}"


def purge_email(conn, email: str) -> int:
    """Delete the rows keyed by email alone. Donations stay for the books, without
    the email, and so do mails sent in the last day: they still count toward the
    provider's rolling quota. Returns the number of rows touched."""
    n = 0
    for row in conn.execute(
            "SELECT rowid FROM campaign_sends WHERE lower(email)=? "
            "AND sent_at >= datetime('now', '-25 hours')", (email,)).fetchall():
        anon = "purged-" + secrets.token_hex(8)
        # Delivery outcomes stay; an open one ('unknown') must never be requeued.
        n += conn.execute("UPDATE campaign_sends SET email=?, unsub_token=?, "
                          "status=CASE WHEN status IN ('sent','bounced') THEN status "
                          "ELSE 'unsubscribed' END, "
                          "message_id=NULL, last_error=NULL WHERE rowid=?",
                          (anon, anon, row["rowid"])).rowcount
    for table in ("subscribers", "suggestions", "campaign_sends", "unsubscribes"):
        n += conn.execute(f"DELETE FROM {table} WHERE lower(email)=?", (email,)).rowcount
    n += conn.execute("UPDATE beers SET email=NULL WHERE lower(email)=?", (email,)).rowcount
    return n


def revoke_whoop_grant(db_path: str, key: str) -> tuple[bool, str]:
    """Revoke the member's grant at WHOOP through the gateway's own client
    (refresh + persist the rotated token first — WHOOP rotates on every use).
    Returns (confirmed, note): confirmed when WHOOP revoked it or there is no
    stored grant; otherwise the note says why not. Imports the gateway lazily so
    the rest of this script stays stdlib-only."""
    import asyncio
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
    from missingmcp import store
    from missingmcp.config import load_config
    from missingmcp.adapters.whoop.api import WhoopApi, WhoopAuthError, WhoopRevokeFailed
    cfg = load_config(os.environ)
    if not (cfg.whoop_client_id and cfg.whoop_client_secret):
        return False, "WHOOP_CLIENT_ID/WHOOP_CLIENT_SECRET not set (run inside the gateway container)"
    conn = store.init_db(db_path)
    try:
        raw = store.get_account_tokens(conn, "whoop", key, cfg.gateway_secret)
        if raw is None:
            return True, "No stored WHOOP grant."
        try:
            asyncio.run(WhoopApi(cfg).revoke_access(conn, key, json.loads(raw)))
        except (WhoopAuthError, WhoopRevokeFailed) as e:
            return False, str(e)
        return True, "Revoked the grant at WHOOP."
    finally:
        conn.close()


def main():
    p = argparse.ArgumentParser(description="Revoke gateway access tokens.")
    p.add_argument("--db", default=None, help="SQLite DB path (default: auto-resolve)")
    p.add_argument("--purge", action="store_true",
                   help="with --account: also delete everything stored for the account")
    p.add_argument("--keep-whoop-grant", action="store_true",
                   help="with a whoop --purge: purge locally even if the grant can't be "
                        "revoked at WHOOP (the member keeps a WHOOP slot)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true", help="list accounts and token counts")
    g.add_argument("--account", metavar="[ADAPTER:]KEY",
                   help="revoke ALL tokens for this account (bare key = garmin)")
    g.add_argument("--device", metavar="HASH_PREFIX",
                   help="revoke one device by its token-hash prefix "
                        "(>=8 chars; a full hash works too)")
    args = p.parse_args()
    if args.purge and not args.account:
        p.error("--purge only makes sense with --account")
    if args.keep_whoop_grant and not args.purge:
        p.error("--keep-whoop-grant only makes sense with --purge")

    db_path = args.db or resolve_db()
    if not os.path.exists(db_path):
        sys.exit(f"DB not found: {db_path}\nSet --db, DB_PATH or DATA_DIR.")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    if args.list:
        rows = conn.execute(
            "SELECT account_key AS key, adapter, COUNT(*) AS n, MAX(last_used) AS last "
            "FROM access_tokens GROUP BY adapter, account_key ORDER BY adapter, account_key"
        ).fetchall()
        if not rows:
            print("No access tokens.")
        for r in rows:
            print(f"  {r['adapter']}:{r['key']:<32} tokens: {r['n']:<3} "
                  f"last used: {r['last'] or '—'}")
        return

    if args.device:
        prefix = args.device.strip().lower().rstrip("…")  # status.py prints "ab12cd34…"
        if len(prefix) < 8:
            sys.exit("Prefix too short — give at least 8 characters (status.py shows them).")
        if not all(c in "0123456789abcdef" for c in prefix):
            sys.exit("Not a token-hash prefix — expected hex characters (status.py shows them).")
        rows = conn.execute(
            "SELECT token_hash, adapter, account_key FROM access_tokens "
            "WHERE token_hash LIKE ?", (prefix + "%",)
        ).fetchall()
        if not rows:
            print(f"No token matches {prefix}…")
            return
        if len(rows) > 1:
            for r in rows:
                print(f"  {r['token_hash'][:16]}…  {r['adapter']}:{r['account_key']}")
            sys.exit(f"Ambiguous prefix — {len(rows)} tokens match; give more characters.")
        cur = conn.execute("DELETE FROM access_tokens WHERE token_hash=?",
                           (rows[0]["token_hash"],))
        conn.commit()
        if cur.rowcount == 0:   # the device refreshed its token since the lookup
            sys.exit(f"Token {prefix}… was just replaced by a refresh — nothing revoked. "
                     "Get the new prefix from status.py and try again.")
        print(f"Revoked device {prefix}… of "
              f"{rows[0]['adapter']}:{rows[0]['account_key']}.")
        return

    adapter, key = parse_account(args.account)
    cur = conn.execute(
        "DELETE FROM access_tokens WHERE adapter=? AND account_key=?", (adapter, key))
    msg = f"Revoked {cur.rowcount} token(s) for {adapter}:{key}."
    conn.commit()   # devices are logged out even if the WHOOP step below stops the purge
    whoop_kept = False
    if args.purge and adapter == "whoop":
        freed, note = revoke_whoop_grant(db_path, key)
        if not freed:
            if not args.keep_whoop_grant:
                sys.exit(f"{msg} NOT purged: {note}. The member may still hold a WHOOP "
                         "slot; rerun, or add --keep-whoop-grant to purge locally anyway.")
            whoop_kept = True
        else:
            msg += f" {note}"
    if args.purge:
        # Again: a pending code may have been exchanged while WHOOP was answering.
        conn.execute("DELETE FROM access_tokens WHERE adapter=? AND account_key=?",
                     (adapter, key))
        conn.execute("DELETE FROM tool_usage WHERE adapter=? AND account_key=?",
                     (adapter, key))
        conn.execute("DELETE FROM daily_activity WHERE adapter=? AND account_key=?",
                     (adapter, key))
        conn.execute("DELETE FROM oauth_codes WHERE adapter=? AND account_key=?",
                     (adapter, key))
        purged = conn.execute(
            "DELETE FROM accounts WHERE adapter=? AND account_key=?", (adapter, key))
        msg += (" Purged the stored account + usage." if purged.rowcount
                else " No stored account row to purge.")
        others = [r["adapter"] for r in conn.execute(
            "SELECT adapter FROM accounts WHERE account_key=? ORDER BY adapter", (key,))]
        if others:   # the unsubscribe must keep protecting an address still in use
            msg += (f" Kept the mailing records: the email still has an account on "
                    f"{', '.join(others)}.")
        else:
            msg += f" Purged {purge_email(conn, key)} mailing/donation record(s)."
    else:
        msg += " They must reconnect in Claude."
    conn.commit()
    if args.purge and adapter == "garmin":   # the only worker-based adapter
        # Like the gateway: users/ lives in DATA_DIR even when the DB doesn't.
        data_dir = os.environ.get("DATA_DIR") or (
            "/data" if os.environ.get("DB_PATH") and not args.db else os.path.dirname(db_path))
        msg += purge_worker_dirs(conn, data_dir, key)
    posthog_event("account_revoked", key, {"adapter": adapter, "purged": bool(args.purge)})
    print(msg)
    if args.purge:
        if adapter == "garmin":
            print("A running gateway stops the account's worker within about a minute.")
        print("Reminder: also delete the person in PostHog "
              "(EU project → People) to complete the off-boarding.")
    if whoop_kept:
        # --keep-whoop-grant: the purge dropped our only handle on the grant. If
        # it (and its slot under the member cap) is still there, the
        # WHOOP_MEMBER_CAP gate and the report's slot line, which count our
        # account rows, undercount by one until the member disconnects the app.
        print(f"WARNING: WHOOP did not confirm the revocation ({note}) — this member "
              "may still hold a slot under WHOOP_MEMBER_CAP, but the gate and "
              "`mmcp report` no longer count it.")


if __name__ == "__main__":
    main()
