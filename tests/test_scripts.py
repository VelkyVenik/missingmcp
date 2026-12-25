"""Operator scripts (scripts/*.py) against a seeded adapter-aware DB.

The scripts are standalone (not a package), so they are loaded via importlib
and driven through their main() with a patched argv.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sqlite3
import subprocess
import sys

import pytest

from missingmcp import store
from missingmcp.workdir import workdir_name

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"
SECRET = "s" * 32


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _no_data_dir(monkeypatch):
    for var in ("DATA_DIR", "DB_PATH"):             # never the developer's own
        monkeypatch.delenv(var, raising=False)


def run_script(name: str, argv: list[str], capsys, monkeypatch) -> str:
    mod = load_script(name)
    monkeypatch.setattr(sys, "argv", [f"{name}.py"] + argv)
    mod.main()
    return capsys.readouterr().out


@pytest.fixture
def seeded_db(tmp_path):
    """Two adapters sharing one email — the trap every query must not fall into."""
    path = str(tmp_path / "gateway.db")
    conn = store.init_db(path)
    store.upsert_account(conn, "garmin", "alice@example.com", '{"tokens": "x"}', SECRET)
    store.upsert_account(conn, "rohlik", "alice@example.com", '{"cookies": "y"}', SECRET)
    store.create_client(conn, "client-1", "secret-hash",
                        ["https://claude.ai/api/mcp/auth_callback"], "Claude", "garmin")
    store.create_access_token(conn, "aa11" + "0" * 60, "garmin", "alice@example.com", "client-1")
    store.create_access_token(conn, "bb22" + "0" * 60, "garmin", "alice@example.com", "client-1")
    store.create_access_token(conn, "cc33" + "0" * 60, "rohlik", "alice@example.com", "client-1")
    store.record_usage(conn, "garmin", "alice@example.com", "get_activities")
    store.record_usage(conn, "garmin", "alice@example.com", "get_activities")
    store.record_usage(conn, "garmin", "alice@example.com", "get_sleep_data")
    store.record_usage(conn, "rohlik", "alice@example.com", "get_cart")
    store.add_subscriber(conn, "sub@example.com")
    store.add_suggestion(conn, "wanter@example.com", "Strava please", wants_updates=True)
    store.add_suggestion(conn, "nomail@example.com", "Oura", wants_updates=False)
    conn.close()
    return path


# --- status.py -------------------------------------------------------------

def test_status_default_is_summary_counts_only(seeded_db, capsys, monkeypatch):
    # Default output is the counts only — no per-account list (which leaks every
    # login email); the breakdown is opt-in behind --detail.
    out = run_script("status", ["--db", seeded_db], capsys, monkeypatch)
    assert "Summary" in out and "Accounts            :" in out   # count line
    assert "garmin:alice@example.com" not in out                 # no per-account list
    assert "aa110000" not in out                                 # no device lines
    assert "--detail" in out                                     # hint to get the list


def test_status_overview_is_adapter_aware(seeded_db, capsys, monkeypatch):
    out = run_script("status", ["--db", seeded_db, "--detail"], capsys, monkeypatch)
    assert "MissingMCP" in out
    assert "Garmin MCP Gateway" not in out
    assert "garmin:alice@example.com" in out
    assert "rohlik:alice@example.com" in out


def test_status_shows_devices_and_usage(seeded_db, capsys, monkeypatch):
    out = run_script("status", ["--db", seeded_db, "--detail"], capsys, monkeypatch)
    assert "aa110000" in out                       # device line: token-hash prefix
    assert "calls: 3 across 2 tool(s)" in out      # garmin usage summary
    assert "calls: 1 across 1 tool(s)" in out      # rohlik usage summary


# --- revoke.py -------------------------------------------------------------

def _tokens(db_path):
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT token_hash, adapter FROM access_tokens ORDER BY token_hash").fetchall()
    conn.close()
    return rows


def test_revoke_account_scopes_to_adapter(seeded_db, capsys, monkeypatch):
    out = run_script("revoke", ["--db", seeded_db, "--account", "garmin:alice@example.com"],
                     capsys, monkeypatch)
    assert "Revoked 2 token(s) for garmin:alice@example.com" in out
    assert [r[1] for r in _tokens(seeded_db)] == ["rohlik"]   # rohlik token untouched
    conn = sqlite3.connect(seeded_db)
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 2  # rows intact
    conn.close()


def test_revoke_bare_key_defaults_to_garmin(seeded_db, capsys, monkeypatch):
    run_script("revoke", ["--db", seeded_db, "--account", "Alice@Example.com"],
               capsys, monkeypatch)                            # also: normalized lowercase
    assert [r[1] for r in _tokens(seeded_db)] == ["rohlik"]


def test_revoke_device_by_prefix(seeded_db, capsys, monkeypatch):
    out = run_script("revoke", ["--db", seeded_db, "--device", "aa110000"],
                     capsys, monkeypatch)
    assert "Revoked device" in out and "garmin:alice@example.com" in out
    hashes = [r[0] for r in _tokens(seeded_db)]
    assert len(hashes) == 2 and not any(h.startswith("aa11") for h in hashes)


def test_revoke_device_ambiguous_prefix_refuses(seeded_db, capsys, monkeypatch):
    conn = store.init_db(seeded_db)
    store.create_access_token(conn, "dd44eeff" + "a" * 56, "garmin", "alice@example.com", "client-1")
    store.create_access_token(conn, "dd44eeff" + "b" * 56, "garmin", "alice@example.com", "client-1")
    conn.close()
    with pytest.raises(SystemExit):
        run_script("revoke", ["--db", seeded_db, "--device", "dd44eeff"], capsys, monkeypatch)
    assert len(_tokens(seeded_db)) == 5                        # nothing deleted


def test_revoke_device_short_prefix_refuses(seeded_db, capsys, monkeypatch):
    with pytest.raises(SystemExit):
        run_script("revoke", ["--db", seeded_db, "--device", "aa11"], capsys, monkeypatch)
    assert len(_tokens(seeded_db)) == 3


def test_revoke_purge_removes_account_and_usage(seeded_db, capsys, monkeypatch):
    out = run_script("revoke",
                     ["--db", seeded_db, "--account", "garmin:alice@example.com", "--purge"],
                     capsys, monkeypatch)
    assert "Purged" in out
    conn = sqlite3.connect(seeded_db)
    assert conn.execute("SELECT adapter FROM accounts").fetchall() == [("rohlik",)]
    assert conn.execute("SELECT DISTINCT adapter FROM tool_usage").fetchall() == [("rohlik",)]
    assert conn.execute("SELECT DISTINCT adapter FROM daily_activity").fetchall() == [("rohlik",)]
    conn.close()


def _seed_email_rows(conn, email):
    store.add_subscriber(conn, email)
    store.add_suggestion(conn, email, "Strava please", wants_updates=False)
    conn.execute("INSERT INTO campaign_sends (campaign_id, email, rank, unsub_token) "
                 "VALUES (1, ?, 0, ?)", (email, "t-" + email))
    conn.execute("INSERT INTO unsubscribes (email, source) VALUES (?, 'link')", (email,))
    conn.execute("INSERT INTO beers (email, beers) VALUES (?, 2)", (email,))
    conn.commit()


def _rows_with(conn, email):
    """{table: rows} for every table that mentions the email in any column."""
    found = {}
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        n = sum(email in map(str, row) for row in conn.execute(f"SELECT * FROM {table}"))
        if n:
            found[table] = n
    return found


def test_purge_leaves_nothing_of_the_account(tmp_path, capsys, monkeypatch):
    path = str(tmp_path / "gateway.db")
    conn = store.init_db(path)
    gone, other = "bob+run@example.com", "bob_run@example.com"
    for email in (gone, other):
        store.upsert_account(conn, "garmin", email, "{}", SECRET)
        store.create_access_token(conn, "h-" + email, "garmin", email, "client-1")
        store.create_code(conn, "c-" + email, "client-1", "https://x", "ch", "S256", "garmin", email)
        store.record_usage(conn, "garmin", email, "get_activities")
        _seed_email_rows(conn, email)
        d = tmp_path / "users" / workdir_name(email) / "tokens"
        d.mkdir(parents=True)
        (d / "garmin_tokens.json").write_text("{}")
    before = _rows_with(conn, other)
    assert len(before) == 10 and _rows_with(conn, gone) == before   # the seed covers every table

    run_script("revoke", ["--db", path, "--account", gone, "--purge"], capsys, monkeypatch)

    assert _rows_with(conn, gone) == {}
    assert conn.execute("SELECT SUM(beers) FROM beers").fetchone()[0] == 4   # donation kept
    assert _rows_with(conn, other) == before
    assert [p.name for p in (tmp_path / "users").iterdir()] == [workdir_name(other)]
    conn.close()


def test_purge_keeps_mailing_rows_while_another_connector_uses_the_email(
        seeded_db, capsys, monkeypatch):
    # Dropping the unsubscribe here would start mailing a user who opted out.
    conn = store.init_db(seeded_db)
    _seed_email_rows(conn, "alice@example.com")
    out = run_script("revoke", ["--db", seeded_db, "--account", "alice@example.com", "--purge"],
                     capsys, monkeypatch)
    assert "rohlik" in out
    left = _rows_with(conn, "alice@example.com")
    assert left["unsubscribes"] == left["subscribers"] == left["campaign_sends"] == 1
    conn.close()


def test_purge_finds_token_files_in_data_dir_when_the_db_is_elsewhere(
        seeded_db, tmp_path, capsys, monkeypatch):
    d = tmp_path / "data" / "users" / "alice@example.com"
    d.mkdir(parents=True)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    run_script("revoke", ["--db", seeded_db, "--account", "alice@example.com", "--purge"],
               capsys, monkeypatch)
    assert not d.exists()


@pytest.mark.parametrize("other", [None, "bob_run@example.com", "bob!run@example.com"])
def test_purge_removes_a_legacy_directory_only_when_no_account_owns_it(
        other, seeded_db, tmp_path, capsys, monkeypatch):
    conn = store.init_db(seeded_db)
    store.upsert_account(conn, "garmin", "bob+run@example.com", "{}", SECRET)
    if other:
        store.upsert_account(conn, "garmin", other, "{}", SECRET)
    conn.close()
    d = tmp_path / "users" / "bob_run@example.com"
    d.mkdir(parents=True)
    out = run_script("revoke", ["--db", seeded_db, "--account", "bob+run@example.com", "--purge"],
                     capsys, monkeypatch)
    assert d.exists() == ("check by hand" in out) == bool(other)


def test_purge_keeps_a_recent_mail_in_the_quota_without_the_email(
        tmp_path, capsys, monkeypatch):
    path = str(tmp_path / "gateway.db")
    conn = store.init_db(path)
    cid = store.create_campaign(conn, "c1", "S", "B", "all", ["bob@example.com"])
    store.mark_send(conn, cid, "bob@example.com", "unknown", message_id="<bob@example.com>")
    run_script("revoke", ["--db", path, "--account", "bob@example.com", "--purge"],
               capsys, monkeypatch)
    assert _rows_with(conn, "bob@example.com") == {}
    assert "bob@" not in str([tuple(r) for r in conn.execute("SELECT * FROM campaign_sends")])
    assert store.sent_since(conn, "2000-01-01") == 1
    assert store.requeue(conn, cid, "unknown") == 0        # never mailed again
    assert store.campaign_counts(conn, cid)["sent"] == 0   # and not a success either
    conn.close()


def test_purge_uses_the_gateways_default_data_dir_with_db_path(
        seeded_db, capsys, monkeypatch):
    # DB_PATH set, DATA_DIR not: the gateway keeps users/ in /data, not by the DB.
    mod = load_script("revoke")
    seen = []
    monkeypatch.setattr(mod, "purge_worker_dirs", lambda conn, d, key: seen.append(d) or "")
    monkeypatch.setenv("DB_PATH", seeded_db)
    monkeypatch.setattr(sys, "argv", ["revoke.py", "--account", "alice@example.com", "--purge"])
    mod.main()
    assert seen == ["/data"]


def test_purge_runs_on_plain_python(seeded_db, tmp_path):
    # -S: no site-packages, like an operator's bare python3.
    d = tmp_path / "users" / "alice@example.com"
    d.mkdir(parents=True)
    r = subprocess.run([sys.executable, "-S", str(SCRIPTS / "revoke.py"), "--db", seeded_db,
                        "--account", "alice@example.com", "--purge"],
                       capture_output=True, text=True, env={})
    assert r.returncode == 0, r.stderr
    assert not d.exists()


@pytest.mark.parametrize("key", ["", ".", ".."])
def test_purge_never_removes_the_users_directory(key, seeded_db, tmp_path, capsys, monkeypatch):
    keep = tmp_path / "users" / "someone@example.com"
    keep.mkdir(parents=True)
    run_script("revoke", ["--db", seeded_db, "--account", key or "garmin:", "--purge"],
               capsys, monkeypatch)
    assert keep.is_dir() and pathlib.Path(seeded_db).exists()


def _whoop_db(tmp_path, fake, monkeypatch, expires_in=3600, token_valid=True):
    """One whoop account whose stored grant points at the fake WHOOP upstream,
    plus the gateway env revoke.py's WHOOP path reads."""
    import json
    import time
    for k, v in {"GATEWAY_SECRET": SECRET, "DATA_DIR": str(tmp_path),
                 "WHOOP_CLIENT_ID": "cid-1", "WHOOP_CLIENT_SECRET": "sec-1",
                 "WHOOP_API_BASE": f"http://127.0.0.1:{fake.port}"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("POSTHOG_API_KEY", raising=False)
    path = str(tmp_path / "gateway.db")
    conn = store.init_db(path)
    blob = {"access_token": "at-old", "refresh_token": "rt-old",
            "expires_at": int(time.time()) + expires_in}
    if token_valid:
        fake.valid_tokens.add("at-old")
    store.upsert_account(conn, "whoop", "w@example.com", json.dumps(blob), SECRET)
    store.create_client(conn, "client-1", "h", ["https://claude.ai/cb"], "Claude", "whoop")
    store.create_access_token(conn, "ee55" + "0" * 60, "whoop", "w@example.com", "client-1")
    store.record_usage(conn, "whoop", "w@example.com", "get_recovery")
    conn.close()
    return path


def _whoop_rows(path):
    conn = sqlite3.connect(path)
    out = {t: conn.execute(f"SELECT COUNT(*) FROM {t} WHERE adapter='whoop'").fetchone()[0]
           for t in ("accounts", "access_tokens", "tool_usage")}
    conn.close()
    return out


def _deletes(fake):
    return [c for c in fake.calls if c[0] == "DELETE"]


def test_revoke_purge_whoop_revokes_the_grant_at_whoop_first(tmp_path, fake_whoop,
                                                              capsys, monkeypatch):
    """A local purge alone would leave the member's slot under WHOOP's member
    cap occupied while the gate and report stop counting it."""
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch)
    out = run_script("revoke", ["--db", db, "--account", "whoop:w@example.com", "--purge"],
                     capsys, monkeypatch)
    assert "Revoked the grant at WHOOP" in out and "WARNING" not in out
    assert [c[1] for c in _deletes(fake_whoop)] == ["/developer/v2/user/access"]
    assert _whoop_rows(db) == {"accounts": 0, "access_tokens": 0, "tool_usage": 0}


def test_revoke_purge_whoop_refreshes_a_rejected_token_before_revoking(tmp_path, fake_whoop,
                                                                       capsys, monkeypatch):
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch, token_valid=False)
    out = run_script("revoke", ["--db", db, "--account", "whoop:w@example.com", "--purge"],
                     capsys, monkeypatch)
    assert "Revoked the grant at WHOOP" in out
    assert len(_deletes(fake_whoop)) == 2          # 401 → forced refresh → retried
    assert _whoop_rows(db)["accounts"] == 0


def test_revoke_purge_whoop_stops_when_whoop_does_not_confirm(tmp_path, fake_whoop,
                                                              capsys, monkeypatch):
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch)
    fake_whoop.revoke_status = 500
    with pytest.raises(SystemExit) as e:
        run_script("revoke", ["--db", db, "--account", "whoop:w@example.com", "--purge"],
                   capsys, monkeypatch)
    assert "NOT purged" in str(e.value) and "HTTP 500" in str(e.value)
    # Devices are logged out, but the account (our handle on the grant) stays.
    assert _whoop_rows(db) == {"accounts": 1, "access_tokens": 0, "tool_usage": 1}


def test_revoke_purge_whoop_keep_grant_purges_locally_with_a_warning(tmp_path, fake_whoop,
                                                                     capsys, monkeypatch):
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch)
    fake_whoop.revoke_status = 500
    out = run_script("revoke", ["--db", db, "--account", "whoop:w@example.com", "--purge",
                                "--keep-whoop-grant"], capsys, monkeypatch)
    assert "WARNING: WHOOP did not confirm" in out and "HTTP 500" in out
    assert _whoop_rows(db)["accounts"] == 0


def test_revoke_purge_whoop_dead_tokens_need_the_override(tmp_path, fake_whoop,
                                                          capsys, monkeypatch):
    """invalid_grant: the member disconnected, or a rotation was lost and they still
    hold a slot. Not a confirmation, so the operator decides."""
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch, expires_in=-10)
    fake_whoop.refresh_fails = True
    argv = ["--db", db, "--account", "whoop:w@example.com", "--purge"]
    with pytest.raises(SystemExit) as e:
        run_script("revoke", argv, capsys, monkeypatch)
    assert "NOT purged" in str(e.value)
    assert _whoop_rows(db)["accounts"] == 1
    out = run_script("revoke", argv + ["--keep-whoop-grant"], capsys, monkeypatch)
    assert "WARNING" in out and not _deletes(fake_whoop)
    assert _whoop_rows(db) == {"accounts": 0, "access_tokens": 0, "tool_usage": 0}


def test_revoke_purge_whoop_override_works_when_whoop_is_unreachable(tmp_path, fake_whoop,
                                                                     capsys, monkeypatch):
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch, expires_in=-10)   # refresh comes first
    monkeypatch.setenv("WHOOP_API_BASE", "http://127.0.0.1:1")
    argv = ["--db", db, "--account", "whoop:w@example.com", "--purge"]
    with pytest.raises(SystemExit) as e:
        run_script("revoke", argv, capsys, monkeypatch)
    assert "unreachable" in str(e.value)
    run_script("revoke", argv + ["--keep-whoop-grant"], capsys, monkeypatch)
    assert _whoop_rows(db)["accounts"] == 0


def test_revoke_purge_whoop_drops_tokens_issued_while_whoop_answers(tmp_path, fake_whoop,
                                                                    capsys, monkeypatch):
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch)
    mod = load_script("revoke")

    def slow_whoop(db_path, key):
        conn = store.init_db(db_path)      # a pending code is exchanged meanwhile
        store.create_access_token(conn, "ff66" + "0" * 60, "whoop", key, "client-1")
        conn.close()
        return True, "Revoked the grant at WHOOP."
    monkeypatch.setattr(mod, "revoke_whoop_grant", slow_whoop)
    monkeypatch.setattr(sys, "argv", ["revoke.py", "--db", db, "--account",
                                      "whoop:w@example.com", "--purge"])
    mod.main()
    assert _whoop_rows(db)["access_tokens"] == 0


def test_revoke_purge_whoop_ambiguous_refresh_error_does_not_purge(tmp_path, fake_whoop,
                                                                   capsys, monkeypatch):
    """A refresh failure other than invalid_grant says nothing about the grant —
    it may still hold a slot, so the purge stops."""
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch, expires_in=-10)
    fake_whoop.refresh_fails = True
    fake_whoop.refresh_fail_error = "server_error"
    with pytest.raises(SystemExit):
        run_script("revoke", ["--db", db, "--account", "whoop:w@example.com", "--purge"],
                   capsys, monkeypatch)
    assert _whoop_rows(db)["accounts"] == 1


def test_revoke_without_purge_never_calls_whoop(tmp_path, fake_whoop, capsys, monkeypatch):
    db = _whoop_db(tmp_path, fake_whoop, monkeypatch)
    run_script("revoke", ["--db", db, "--account", "whoop:w@example.com"], capsys, monkeypatch)
    assert not fake_whoop.calls
    assert _whoop_rows(db) == {"accounts": 1, "access_tokens": 0, "tool_usage": 1}


def test_revoke_device_accepts_pasted_prefix_with_ellipsis(seeded_db, capsys, monkeypatch):
    out = run_script("revoke", ["--db", seeded_db, "--device", "aa110000…"],
                     capsys, monkeypatch)                  # pasted straight from status.py
    assert "Revoked device" in out
    assert len(_tokens(seeded_db)) == 2


def test_revoke_device_rejects_non_hex_prefix(seeded_db, capsys, monkeypatch):
    with pytest.raises(SystemExit):
        run_script("revoke", ["--db", seeded_db, "--device", "aa11%000"], capsys, monkeypatch)
    assert len(_tokens(seeded_db)) == 3                    # nothing deleted


# --- usage.py --------------------------------------------------------------

def test_usage_summary_groups_by_adapter(seeded_db, capsys, monkeypatch):
    out = run_script("usage", ["--db", seeded_db], capsys, monkeypatch)
    assert "garmin:alice@example.com" in out       # two lines, not one merged line
    assert "rohlik:alice@example.com" in out
    assert "MissingMCP" in out


def test_usage_account_filter_is_adapter_aware(seeded_db, capsys, monkeypatch):
    out = run_script("usage", ["--db", seeded_db, "--account", "rohlik:alice@example.com"],
                     capsys, monkeypatch)
    assert "get_cart" in out
    assert "get_activities" not in out


def test_usage_bare_account_defaults_to_garmin(seeded_db, capsys, monkeypatch):
    out = run_script("usage", ["--db", seeded_db, "--account", "alice@example.com"],
                     capsys, monkeypatch)
    assert "get_activities" in out
    assert "get_cart" not in out


def test_usage_tools_leaderboard_shows_adapter(seeded_db, capsys, monkeypatch):
    out = run_script("usage", ["--db", seeded_db, "--tools"], capsys, monkeypatch)
    assert "garmin:get_activities" in out
    assert "rohlik:get_cart" in out


# --- subscribers.py --------------------------------------------------------

def test_subscribers_lists_subscribers_and_suggestions(seeded_db, capsys, monkeypatch):
    out = run_script("subscribers", ["--db", seeded_db], capsys, monkeypatch)
    assert "sub@example.com" in out
    assert "wanter@example.com" in out          # opted in via suggestion checkbox
    assert "Strava please" in out               # suggestion description shown
    assert "Newsletter subscribers: 2" in out   # sub@ + wanter@ (nomail@ opted out)
    assert "Connector suggestions: 2" in out


def test_subscribers_emails_only_mode(seeded_db, capsys, monkeypatch):
    out = run_script("subscribers", ["--db", seeded_db, "--emails"], capsys, monkeypatch)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert set(lines) == {"sub@example.com", "wanter@example.com"}
    assert "Strava" not in out                  # emails-only: no descriptions/headers


def test_subscribers_multiline_description_is_flattened(tmp_path, capsys, monkeypatch):
    path = str(tmp_path / "gateway.db")
    conn = store.init_db(path)
    store.add_suggestion(conn, "ml@example.com", "line one\nline two\twith tab", wants_updates=False)
    conn.close()
    out = run_script("subscribers", ["--db", path], capsys, monkeypatch)
    assert "line one line two with tab" in out       # normalized to single spaces
    assert "oneline" not in out                       # words not glued together


# --- campaign.py -----------------------------------------------------------

def test_campaign_create_start_status(seeded_db, tmp_path, capsys, monkeypatch):
    d = tmp_path / "campaigns"
    d.mkdir()
    (d / "hello.txt").write_text("Subject: Big news\n\nHi there,\nit works now.\n")
    out = run_script("campaign", ["--db", seeded_db, "create", "hello", "--dir", str(d)],
                     capsys, monkeypatch)
    # alice (one person on two adapters) + sub@ + wanter@ — nomail@ never opted in
    assert "3 recipients" in out
    conn = sqlite3.connect(seeded_db)
    assert conn.execute("SELECT subject, body, status FROM campaigns").fetchone() == (
        "Big news", "Hi there,\nit works now.", "draft")
    assert conn.execute("SELECT email FROM campaign_sends ORDER BY rank").fetchall()[0] == (
        "alice@example.com",)                       # the only active user goes first
    conn.close()

    run_script("campaign", ["--db", seeded_db, "start", "hello"], capsys, monkeypatch)
    out = run_script("campaign", ["--db", seeded_db, "status"], capsys, monkeypatch)
    assert "hello [active, all] pending 3" in out
    assert "@" not in out.split("\n", 1)[1]         # status never prints addresses

    run_script("campaign", ["--db", seeded_db, "unsubscribe", "Sub@Example.com"],
               capsys, monkeypatch)
    out = run_script("campaign", ["--db", seeded_db, "status", "hello"], capsys, monkeypatch)
    assert "pending 2 · unsubscribed 1" in out


def test_campaign_create_rejects_missing_subject(seeded_db, tmp_path, capsys, monkeypatch):
    d = tmp_path / "campaigns"
    d.mkdir()
    (d / "bad.txt").write_text("No subject here\n\nbody\n")
    with pytest.raises(SystemExit):
        run_script("campaign", ["--db", seeded_db, "create", "bad", "--dir", str(d)],
                   capsys, monkeypatch)
