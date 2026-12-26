import sqlite3
import time
import pytest
from missingmcp import store

SECRET = "k" * 40


@pytest.fixture
def conn():
    c = store.init_db(":memory:")
    yield c
    c.close()


def test_crypto_roundtrip():
    blob = store.encrypt(SECRET, "hello-tokens")
    assert blob != "hello-tokens"
    assert store.decrypt(SECRET, blob) == "hello-tokens"


def test_decrypt_with_wrong_secret_fails():
    blob = store.encrypt(SECRET, "secret")
    with pytest.raises(Exception):
        store.decrypt("w" * 40, blob)


def test_hash_token_is_stable_and_hex():
    h = store.hash_token("abc")
    assert h == store.hash_token("abc")
    assert len(h) == 64


def test_account_upsert_and_fetch(conn):
    store.upsert_account(conn, "garmin", "me@x.cz", '{"t":1}', SECRET)
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", SECRET) == '{"t":1}'
    store.upsert_account(conn, "garmin", "me@x.cz", '{"t":2}', SECRET)
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", SECRET) == '{"t":2}'
    assert store.get_account_tokens(conn, "garmin", "absent@x.cz", SECRET) is None


def test_access_token_maps_to_account(conn):
    store.upsert_account(conn, "garmin", "me@x.cz", "{}", SECRET)
    store.create_access_token(conn, "hash1", "garmin", "me@x.cz", "client1")
    assert store.account_key_for_token_hash(conn, "hash1") == ("garmin", "me@x.cz")
    assert store.account_key_for_token_hash(conn, "nope") is None


def test_access_token_expiry(conn):
    store.create_access_token(conn, "h_exp", "garmin", "me@x.cz", "c1", ttl=-1)    # already expired
    store.create_access_token(conn, "h_live", "garmin", "me@x.cz", "c1", ttl=3600)
    store.create_access_token(conn, "h_forever", "garmin", "me@x.cz", "c1")        # ttl=0 -> no expiry
    assert store.account_key_for_token_hash(conn, "h_exp") is None       # rejected
    assert store.account_key_for_token_hash(conn, "h_live") == ("garmin", "me@x.cz")
    assert store.account_key_for_token_hash(conn, "h_forever") == ("garmin", "me@x.cz")


def test_cleanup_expired_tokens(conn):
    store.create_access_token(conn, "h_exp", "garmin", "me@x.cz", "c1", ttl=-1)
    store.create_access_token(conn, "h_live", "garmin", "me@x.cz", "c1", ttl=3600)
    store.cleanup_expired_tokens(conn)
    assert conn.execute("SELECT COUNT(*) FROM access_tokens").fetchone()[0] == 1  # only h_live


def test_revoke_account_and_token(conn):
    store.create_access_token(conn, "h1", "garmin", "me@x.cz", "c1")
    store.create_access_token(conn, "h2", "garmin", "me@x.cz", "c2")
    store.create_access_token(conn, "h3", "garmin", "other@x.cz", "c1")
    assert store.revoke_account(conn, "garmin", "me@x.cz") == 2
    assert store.account_key_for_token_hash(conn, "h1") is None
    assert store.account_key_for_token_hash(conn, "h3") == ("garmin", "other@x.cz")   # untouched
    assert store.revoke_token(conn, "h3") == 1
    assert store.account_key_for_token_hash(conn, "h3") is None
    assert store.revoke_token(conn, "nope") == 0


def test_record_usage_counts(conn):
    store.record_usage(conn, "garmin", "me@x.cz", "get_activities")
    store.record_usage(conn, "garmin", "me@x.cz", "get_activities")
    store.record_usage(conn, "garmin", "me@x.cz", "tools/list")
    store.record_usage(conn, "garmin", "other@x.cz", "get_activities")
    rows = {r["tool"]: r["calls"] for r in conn.execute(
        "SELECT tool, calls FROM tool_usage WHERE account_key='me@x.cz'")}
    assert rows == {"get_activities": 2, "tools/list": 1}
    total = conn.execute("SELECT SUM(calls) FROM tool_usage WHERE tool='get_activities'").fetchone()[0]
    assert total == 3


def _seed_usage(conn, rows, when="2026-07-17 12:00:00"):
    for adapter, key, tool in rows:
        conn.execute(
            "INSERT INTO tool_usage (adapter, account_key, tool, calls, last_used) "
            "VALUES (?,?,?,1,?)", (adapter, key, tool, when))
    conn.commit()


DAY = ("2026-07-17 00:00:00", "2026-07-18 00:00:00")


def test_active_accounts_excludes_protocol_traffic(conn):
    """A client that only completed the handshake is connected, not active —
    Claude re-runs initialize/tools-list on every connector refresh."""
    _seed_usage(conn, [
        ("garmin", "caller@x.cz", "get_activities"),            # real invocation
        ("garmin", "lurker@x.cz", "initialize"),                # handshake only
        ("garmin", "lurker@x.cz", "tools/list"),
        ("garmin", "lurker@x.cz", "notifications/initialized"),
        ("garmin", "lurker@x.cz", "prompts/list"),
    ])
    assert store.active_accounts_between(conn, *DAY) == {"garmin": 1}


def test_active_accounts_counts_an_account_once_across_tools(conn):
    _seed_usage(conn, [
        ("garmin", "me@x.cz", "get_activities"),
        ("garmin", "me@x.cz", "get_sleep_data"),
        ("whoop",  "me@x.cz", "get_recoveries"),   # same person, other adapter
    ])
    assert store.active_accounts_between(conn, *DAY) == {"garmin": 1, "whoop": 1}


def test_active_accounts_empty_when_only_protocol_traffic(conn):
    _seed_usage(conn, [("garmin", "lurker@x.cz", m) for m in store.PROTOCOL_METHODS])
    assert store.active_accounts_between(conn, *DAY) == {}


def test_active_accounts_ignores_client_discovery_methods(conn):
    # Method names real clients send on connect (prod, 2026-11-07); none of
    # them is a user asking for anything.
    _seed_usage(conn, [("garmin", "lurker@x.cz", m) for m in (
        "server/discover", "resources/read", "notifications/roots/list_changed")]
        + [("garmin", "me@x.cz", "get_activities")])
    assert store.active_accounts_between(conn, *DAY) == {"garmin": 1}


def _days(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT adapter, account_key, day FROM daily_activity"))


def test_record_usage_marks_the_day_active_for_real_tools_only(conn):
    store.record_usage(conn, "garmin", "me@x.cz", "get_activities")
    store.record_usage(conn, "garmin", "me@x.cz", "get_sleep_data")   # same day → one row
    store.record_usage(conn, "garmin", "lurker@x.cz", "tools/list")   # protocol → no row
    today = conn.execute("SELECT date('now')").fetchone()[0]
    assert _days(conn) == [("garmin", "me@x.cz", today)]


def test_usage_buffer_records_active_days_at_call_time(conn, monkeypatch):
    _accounts(conn, "me@x.cz", "lurker@x.cz")
    buf = store.UsageBuffer()
    monkeypatch.setattr(store.time, "time", lambda: 1784332799.0)   # 2026-07-17 23:59:59 UTC
    buf.add("garmin", "me@x.cz", "get_activities")
    buf.add("garmin", "lurker@x.cz", "server/discover")
    monkeypatch.setattr(store.time, "time", lambda: 1784332801.0)   # 2026-07-18 00:00:01 UTC
    buf.add("garmin", "me@x.cz", "get_activities")
    buf.flush(conn)
    assert _days(conn) == [("garmin", "me@x.cz", "2026-07-17"),
                           ("garmin", "me@x.cz", "2026-07-18")]


def test_usage_buffer_drops_active_days_of_purged_account(conn):
    _accounts(conn, "gone@x.cz")
    buf = store.UsageBuffer()
    buf.add("garmin", "gone@x.cz", "get_activities")
    conn.execute("DELETE FROM accounts WHERE account_key='gone@x.cz'")
    conn.commit()
    buf.flush(conn)
    assert _days(conn) == []


def test_usage_buffer_requeues_active_days_on_db_error():
    buf = store.UsageBuffer()
    buf.add("garmin", "me@x.cz", "t")
    broken = store.init_db(":memory:")
    broken.execute("DROP TABLE daily_activity")
    with pytest.raises(Exception):
        buf.flush(broken)
    good = store.init_db(":memory:")
    _accounts(good, "me@x.cz")
    buf.flush(good)
    assert len(_days(good)) == 1


def test_active_accounts_on_days_counts_each_account_once(conn):
    conn.executemany("INSERT INTO daily_activity VALUES (?,?,?)", [
        ("garmin", "a@x", "2026-07-15"), ("garmin", "a@x", "2026-07-16"),
        ("garmin", "b@x", "2026-07-16"), ("whoop", "a@x", "2026-07-16"),
        ("garmin", "c@x", "2026-07-20"),
    ])
    assert store.active_accounts_on_days(conn, "2026-07-15", "2026-07-16") == {"garmin": 2, "whoop": 1}
    assert store.active_accounts_on_days(conn, "2026-07-16", "2026-07-16") == {"garmin": 2, "whoop": 1}


def test_prune_daily_activity_keeps_recent_days(conn):
    conn.execute("INSERT INTO daily_activity VALUES ('garmin','old@x', date('now','-401 days'))")
    conn.execute("INSERT INTO daily_activity VALUES ('garmin','new@x', date('now','-399 days'))")
    conn.commit()
    assert store.prune_daily_activity(conn) == 1
    assert [r[1] for r in _days(conn)] == ["new@x"]


def test_client_roundtrip(conn):
    store.create_client(conn, "c1", "secret_hash", ["https://a/cb", "https://b/cb"], "Claude", "garmin")
    c = store.get_client(conn, "c1")
    assert c["client_secret_hash"] == "secret_hash"
    assert c["redirect_uris"] == ["https://a/cb", "https://b/cb"]


def test_code_is_one_time(conn):
    store.create_code(conn, "ch", "c1", "https://a/cb", "challenge", "S256", "garmin", "me@x.cz")
    row = store.consume_code(conn, "ch")
    assert row["account_key"] == "me@x.cz"
    assert row["adapter"] == "garmin"
    assert row["code_challenge"] == "challenge"
    assert store.consume_code(conn, "ch") is None  # already consumed


def test_expired_code_returns_none(conn):
    store.create_code(conn, "ch", "c1", "https://a/cb", "x", "S256", "garmin", "me@x.cz", ttl=-1)
    assert store.consume_code(conn, "ch") is None


def test_list_accounts_returns_all(conn):
    store.upsert_account(conn, "garmin", "a@x.cz", "{}", SECRET)
    store.upsert_account(conn, "garmin", "b@x.cz", "{}", SECRET)
    rows = store.list_accounts(conn)
    keys = {r["account_key"] for r in rows}
    assert keys == {"a@x.cz", "b@x.cz"}
    assert all("created_at" in r and "updated_at" in r for r in rows)


def test_cleanup_expired_codes_removes_only_expired(conn):
    store.create_code(conn, "expired", "c1", "https://a/cb", "ch", "S256", "garmin", "me@x.cz", ttl=-1)
    store.create_code(conn, "valid", "c1", "https://a/cb", "ch", "S256", "garmin", "me@x.cz", ttl=600)
    store.cleanup_expired_codes(conn)
    remaining = conn.execute("SELECT code_hash FROM oauth_codes").fetchall()
    hashes = {r["code_hash"] for r in remaining}
    assert hashes == {"valid"}


def test_cleanup_orphan_clients_sweeps_by_last_activity(conn):
    # An orphan (0 tokens) UNUSED longer than the threshold — a DCR whose OAuth
    # never completed, or a registration nothing touched since. This one goes.
    store.create_client(conn, "old_unused", "sh", ["https://a/cb"], "Claude", "garmin")
    conn.execute("UPDATE oauth_clients SET created_at=datetime('now','-2 hours'), "
                 "last_seen=datetime('now','-2 hours') WHERE client_id='old_unused'")
    # Old by CREATION but recently used (a cached Claude-org registration whose
    # user came back after a pause) — sweeping it would strand the user on
    # "unknown client_id" (oauth-client-lifecycle §1). Must be kept.
    store.create_client(conn, "old_but_used", "sh", ["https://a/cb"], "Claude", "garmin")
    conn.execute("UPDATE oauth_clients SET created_at=datetime('now','-2 hours') "
                 "WHERE client_id='old_but_used'")
    # A fresh orphan — could still be an in-flight OAuth flow; must be kept.
    store.create_client(conn, "fresh_orphan", "sh", ["https://a/cb"], "Claude", "garmin")
    # A client that produced a token — kept regardless of age or activity.
    store.create_client(conn, "has_token", "sh", ["https://a/cb"], "Claude", "garmin")
    conn.execute("UPDATE oauth_clients SET created_at=datetime('now','-2 hours'), "
                 "last_seen=datetime('now','-2 hours') WHERE client_id='has_token'")
    store.create_access_token(conn, "tok1", "garmin", "me@x.cz", "has_token")
    conn.commit()

    deleted = store.cleanup_orphan_clients(conn, older_than_seconds=3600)

    assert deleted == 1
    remaining = {r["client_id"] for r in conn.execute("SELECT client_id FROM oauth_clients")}
    assert remaining == {"old_but_used", "fresh_orphan", "has_token"}


def test_get_client_stamps_last_seen(conn):
    # Every authorize/token use flows through get_client; the stamp is what
    # keeps a long-idle but still-cached client out of the orphan sweep.
    store.create_client(conn, "c1", "sh", ["https://a/cb"], "Claude", "garmin")
    conn.execute("UPDATE oauth_clients SET last_seen=datetime('now','-40 days') "
                 "WHERE client_id='c1'")
    conn.commit()
    assert store.get_client(conn, "c1") is not None
    seen = conn.execute(
        "SELECT last_seen >= datetime('now','-1 minute') AS fresh FROM oauth_clients "
        "WHERE client_id='c1'").fetchone()["fresh"]
    assert seen == 1
    assert store.get_client(conn, "nope") is None    # unknown id: no crash, no stamp


def test_purge_adapter_removes_all_rows_for_that_adapter_only(conn):
    # A retired adapter with data across every table.
    store.upsert_account(conn, "rohlik", "me@x.cz", "{}", SECRET)
    store.create_access_token(conn, "rtok", "rohlik", "me@x.cz", "rc")
    store.create_client(conn, "rc", "sh", ["https://a/cb"], "Claude", "rohlik")
    store.create_code(conn, "rcode", "rc", "https://a/cb", "ch", "S256", "rohlik", "me@x.cz")
    store.record_usage(conn, "rohlik", "me@x.cz", "get_cart")
    # A live adapter's data that must survive untouched.
    store.upsert_account(conn, "garmin", "me@x.cz", "{}", SECRET)
    store.create_access_token(conn, "gtok", "garmin", "me@x.cz", "gc")
    store.create_client(conn, "gc", "sh", ["https://a/cb"], "Claude", "garmin")
    store.record_usage(conn, "garmin", "me@x.cz", "get_activities")

    counts = store.purge_adapter(conn, "rohlik")

    assert counts == {"accounts": 1, "access_tokens": 1, "oauth_clients": 1,
                      "oauth_codes": 1, "tool_usage": 1, "daily_activity": 1}
    for table in ("accounts", "access_tokens", "oauth_clients", "oauth_codes", "tool_usage",
                  "daily_activity"):
        n = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE adapter='rohlik'").fetchone()[0]
        assert n == 0, f"{table} still has rohlik rows"
    # garmin intact
    assert store.account_key_for_token_hash(conn, "gtok") == ("garmin", "me@x.cz")
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", SECRET) == "{}"
    assert conn.execute("SELECT COUNT(*) FROM oauth_clients WHERE adapter='garmin'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM tool_usage WHERE adapter='garmin'").fetchone()[0] == 1


def test_purge_adapter_is_a_noop_for_absent_adapter(conn):
    store.upsert_account(conn, "garmin", "me@x.cz", "{}", SECRET)
    counts = store.purge_adapter(conn, "rohlik")
    assert counts == {"accounts": 0, "access_tokens": 0, "oauth_clients": 0,
                      "oauth_codes": 0, "tool_usage": 0, "daily_activity": 0}
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", SECRET) == "{}"


def _build_v0_db(path):
    """Create a pre-migration (v0) DB with the OLD Garmin-specific schema and one
    row per table, so we can prove the migration preserves data."""
    import sqlite3
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE garmin_accounts (
            garmin_user_key TEXT PRIMARY KEY, garmin_tokens_enc TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')), updated_at TEXT DEFAULT (datetime('now')));
        CREATE TABLE access_tokens (
            token_hash TEXT PRIMARY KEY, garmin_user_key TEXT NOT NULL, client_id TEXT,
            created_at TEXT DEFAULT (datetime('now')), last_used TEXT, expires_at INTEGER);
        CREATE TABLE oauth_clients (
            client_id TEXT PRIMARY KEY, client_secret_hash TEXT NOT NULL,
            redirect_uris TEXT NOT NULL, client_name TEXT, created_at TEXT DEFAULT (datetime('now')));
        CREATE TABLE oauth_codes (
            code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL,
            code_challenge TEXT, code_challenge_method TEXT, garmin_user_key TEXT NOT NULL,
            expires_at INTEGER NOT NULL, created_at TEXT DEFAULT (datetime('now')));
        CREATE TABLE tool_usage (
            garmin_user_key TEXT NOT NULL, tool TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0,
            last_used TEXT, PRIMARY KEY (garmin_user_key, tool));
        INSERT INTO garmin_accounts (garmin_user_key, garmin_tokens_enc) VALUES ('me@x.cz', 'NONCE:CIPHER');
        INSERT INTO access_tokens (token_hash, garmin_user_key, client_id) VALUES ('th1', 'me@x.cz', 'c1');
        INSERT INTO oauth_clients (client_id, client_secret_hash, redirect_uris, client_name)
            VALUES ('c1', 'sh', '["https://a/cb"]', 'Claude');
        INSERT INTO tool_usage (garmin_user_key, tool, calls) VALUES ('me@x.cz', 'get_activities', 5);
    """)
    c.commit(); c.close()


def test_migration_v0_to_v1_preserves_data(tmp_path):
    db = str(tmp_path / "old.db")
    _build_v0_db(db)
    conn = store.init_db(db)                      # runs the migration
    # accounts carries the old garmin row under adapter='garmin', ciphertext verbatim
    row = conn.execute(
        "SELECT adapter, account_key, blob_enc FROM accounts").fetchone()
    assert (row["adapter"], row["account_key"], row["blob_enc"]) == ("garmin", "me@x.cz", "NONCE:CIPHER")
    # renamed column + backfilled adapter on the other tables
    at = conn.execute("SELECT adapter, account_key FROM access_tokens WHERE token_hash='th1'").fetchone()
    assert (at["adapter"], at["account_key"]) == ("garmin", "me@x.cz")
    tu = conn.execute("SELECT adapter, account_key, calls FROM tool_usage").fetchone()
    assert (tu["adapter"], tu["account_key"], tu["calls"]) == ("garmin", "me@x.cz", 5)
    assert conn.execute("SELECT adapter FROM oauth_clients WHERE client_id='c1'").fetchone()["adapter"] == "garmin"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='garmin_accounts'").fetchone()[0] == 0
    conn.close()


def test_migration_is_idempotent(tmp_path):
    db = str(tmp_path / "old.db")
    _build_v0_db(db)
    store.init_db(db).close()          # migrate once
    conn = store.init_db(db)           # re-open: must be a no-op, data intact
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()


def test_migration_rolls_back_and_stays_remigratable(tmp_path, monkeypatch):
    """A crash mid-migration must roll back atomically (no orphan `accounts`
    table) and leave the DB re-migratable on the next init_db."""
    db = str(tmp_path / "old.db")
    _build_v0_db(db)
    # Inject a failing statement partway through the migration.
    broken = list(store._MIGRATE_V1) + ["THIS IS NOT VALID SQL"]
    monkeypatch.setattr(store, "_MIGRATE_V1", broken)
    with pytest.raises(Exception):
        store.init_db(db).close()
    # Reopen with the real (unpatched) migration list: it must succeed, proving
    # the failed attempt left no orphan `accounts` table and the v0 data intact.
    monkeypatch.undo()
    conn = store.init_db(db)
    row = conn.execute("SELECT adapter, account_key, blob_enc FROM accounts").fetchone()
    assert (row["adapter"], row["account_key"], row["blob_enc"]) == ("garmin", "me@x.cz", "NONCE:CIPHER")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()


def _build_v1_db(path: str) -> None:
    """A pre-last_seen (user_version 1) DB: adapter-aware schema, but
    oauth_clients has no last_seen column."""
    import sqlite3
    c = sqlite3.connect(path)
    c.executescript("""
        PRAGMA user_version = 1;
        CREATE TABLE oauth_clients (
            client_id TEXT PRIMARY KEY, adapter TEXT NOT NULL,
            client_secret_hash TEXT NOT NULL, redirect_uris TEXT NOT NULL,
            client_name TEXT, created_at TEXT DEFAULT (datetime('now')));
        INSERT INTO oauth_clients (client_id, adapter, client_secret_hash, redirect_uris,
                                   client_name, created_at)
            VALUES ('c1', 'garmin', 'sh', '["https://a/cb"]', 'Claude',
                    '2026-06-01 10:00:00');
    """)
    c.commit(); c.close()


def test_migration_v1_to_v2_backfills_last_seen(tmp_path):
    db = str(tmp_path / "v1.db")
    _build_v1_db(db)
    conn = store.init_db(db)
    # existing rows: last_seen seeded from created_at, so a just-migrated DB
    # doesn't insta-sweep everything (nor keep NULLs forever)
    row = conn.execute(
        "SELECT last_seen, created_at FROM oauth_clients WHERE client_id='c1'").fetchone()
    assert row["last_seen"] == row["created_at"] == "2026-06-01 10:00:00"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    # re-open: idempotent
    conn.close()
    conn = store.init_db(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()


def test_add_subscriber_is_idempotent(conn):
    store.add_subscriber(conn, "fan@example.com")
    store.add_subscriber(conn, "fan@example.com")          # duplicate — silent no-op
    subs = store.list_subscribers(conn)
    assert [s["email"] for s in subs] == ["fan@example.com"]
    assert subs[0]["created_at"]                           # timestamp filled


def test_add_suggestion_without_updates_does_not_subscribe(conn):
    store.add_suggestion(conn, "a@example.com", "Strava please", wants_updates=False)
    sugg = store.list_suggestions(conn)
    assert len(sugg) == 1
    assert sugg[0]["email"] == "a@example.com"
    assert sugg[0]["description"] == "Strava please"
    assert sugg[0]["wants_updates"] == 0
    assert store.list_subscribers(conn) == []              # not added to newsletter


def test_add_suggestion_with_updates_also_subscribes(conn):
    store.add_suggestion(conn, "b@example.com", "Oura", wants_updates=True)
    assert [s["email"] for s in store.list_subscribers(conn)] == ["b@example.com"]
    assert store.list_suggestions(conn)[0]["wants_updates"] == 1


def test_suggestion_allows_repeat_email(conn):
    # suggestions are a log, not a set — the same person may suggest twice
    store.add_suggestion(conn, "c@example.com", "Fitbit", wants_updates=False)
    store.add_suggestion(conn, "c@example.com", "Withings", wants_updates=False)
    assert len(store.list_suggestions(conn)) == 2


def test_token_last_used_written_at_most_once_per_resolution(conn):
    store.create_access_token(conn, "h1", "garmin", "me@x.cz", "c1")
    last = lambda: conn.execute(
        "SELECT last_used FROM access_tokens WHERE token_hash='h1'").fetchone()[0]
    assert store.account_key_for_token_hash(conn, "h1") == ("garmin", "me@x.cz")
    first = last()
    assert first is not None
    # a fresh last_used is left alone ...
    conn.execute("UPDATE access_tokens SET last_used=datetime('now','-60 seconds')")
    conn.commit()
    kept = last()
    store.account_key_for_token_hash(conn, "h1")
    assert last() == kept
    # ... a stale one is refreshed
    conn.execute("UPDATE access_tokens SET last_used=?", ("2000-01-01 00:00:00",))
    conn.commit()
    store.account_key_for_token_hash(conn, "h1")
    assert last() > "2000-01-01 00:00:00"


def _accounts(conn, *keys):
    for key in keys:
        store.upsert_account(conn, "garmin", key, "{}", SECRET)


def test_usage_buffer_accumulates_until_flush(conn):
    _accounts(conn, "me@x.cz", "other@x.cz")
    buf = store.UsageBuffer()
    buf.add("garmin", "me@x.cz", "get_activities")
    buf.add("garmin", "me@x.cz", "get_activities")
    buf.add("garmin", "other@x.cz", "tools/list")
    assert conn.execute("SELECT COUNT(*) FROM tool_usage").fetchone()[0] == 0
    assert buf.flush(conn) == 2
    assert buf.flush(conn) == 0                      # drained
    store.record_usage(conn, "garmin", "me@x.cz", "get_activities")
    buf.add("garmin", "me@x.cz", "get_activities")
    buf.flush(conn)
    rows = {(r["account_key"], r["tool"]): r["calls"] for r in conn.execute(
        "SELECT account_key, tool, calls, last_used FROM tool_usage")}
    assert rows == {("me@x.cz", "get_activities"): 4, ("other@x.cz", "tools/list"): 1}
    assert conn.execute("SELECT COUNT(*) FROM tool_usage WHERE last_used IS NULL"
                        ).fetchone()[0] == 0


def test_usage_buffer_keeps_newest_last_used(conn):
    _accounts(conn, "me@x.cz")
    conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls, last_used) VALUES ('garmin','me@x.cz','t',1,'2999-01-01 00:00:00')")
    conn.commit()
    buf = store.UsageBuffer()
    buf.add("garmin", "me@x.cz", "t")
    buf.flush(conn)
    assert conn.execute("SELECT last_used FROM tool_usage").fetchone()[0] == "2999-01-01 00:00:00"


def test_usage_buffer_requeues_on_db_error():
    buf = store.UsageBuffer()
    buf.add("garmin", "me@x.cz", "t")
    broken = store.init_db(":memory:")
    broken.execute("DROP TABLE tool_usage")
    with pytest.raises(Exception):
        buf.flush(broken)
    assert buf.pending() == 1                        # batch requeued, not lost
    good = store.init_db(":memory:")
    _accounts(good, "me@x.cz")
    buf.add("garmin", "me@x.cz", "t")
    assert buf.flush(good) == 1
    assert good.execute("SELECT calls FROM tool_usage").fetchone()[0] == 2


def test_usage_buffer_drops_counts_of_purged_account(conn):
    """revoke.py --purge between a call and the flush: the flush must not
    resurrect the account's tool_usage rows."""
    _accounts(conn, "me@x.cz", "gone@x.cz")
    buf = store.UsageBuffer()
    buf.add("garmin", "me@x.cz", "t")
    buf.add("garmin", "gone@x.cz", "t")
    conn.execute("DELETE FROM accounts WHERE account_key='gone@x.cz'")
    conn.commit()
    buf.flush(conn)
    assert [r[0] for r in conn.execute("SELECT account_key FROM tool_usage")] == ["me@x.cz"]
    assert buf.pending() == 0


def test_init_db_adds_refresh_columns_to_an_old_db(tmp_path):
    import sqlite3
    db = str(tmp_path / "old.db")
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE access_tokens (token_hash TEXT PRIMARY KEY, adapter TEXT NOT NULL, "
                "account_key TEXT NOT NULL, client_id TEXT, created_at TEXT, last_used TEXT, "
                "expires_at INTEGER)")
    old.execute("INSERT INTO access_tokens (token_hash, adapter, account_key) VALUES ('h', 'garmin', 'a')")
    old.commit(); old.close()
    conn = store.init_db(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(access_tokens)")}
    assert {"refresh_hash", "refresh_expires_at"} <= cols
    assert store.account_key_for_token_hash(conn, "h") == ("garmin", "a")   # old grants keep working


def test_init_db_finishes_an_interrupted_refresh_migration(tmp_path):
    db = str(tmp_path / "half.db")
    conn = store.init_db(db)
    conn.execute("ALTER TABLE access_tokens DROP COLUMN refresh_expires_at")
    conn.commit(); conn.close()
    conn = store.init_db(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(access_tokens)")}
    assert {"refresh_hash", "refresh_expires_at"} <= cols


def test_refresh_never_resurrects_a_grant_revoked_mid_rotation(tmp_path):
    # revoke.py is a separate process: its delete can land between rotation's
    # lookup and its own delete (= when the write transaction begins).
    db = str(tmp_path / "gw.db")
    conn, revoker = store.init_db(db), store.init_db(db)
    store.upsert_account(conn, "garmin", "me@x.cz", "{}", SECRET)
    store.create_access_token(conn, "old", "garmin", "me@x.cz", "c1",
                              ttl=60, refresh_hash="rt", refresh_ttl=60)

    def revoke_on_begin(sql):
        if sql.startswith("BEGIN"):
            conn.set_trace_callback(None)
            revoker.execute("DELETE FROM access_tokens")
            revoker.commit()
    conn.set_trace_callback(revoke_on_begin)
    assert store.rotate_refresh_token(conn, "rt", "c1", "new", "rt2", 60, 60) \
        == "refresh_not_found_or_expired"
    assert conn.execute("SELECT COUNT(*) FROM access_tokens").fetchone()[0] == 0


def test_update_account_blob_never_revives_a_purged_account(tmp_path):
    conn = store.init_db(str(tmp_path / "g.db"))
    secret = "s" * 32
    store.upsert_account(conn, "garmin", "a@x.cz", "old", secret)
    store.update_account_blob(conn, "garmin", "a@x.cz", "new", secret)
    assert store.get_account_tokens(conn, "garmin", "a@x.cz", secret) == "new"
    store.delete_account(conn, "garmin", "a@x.cz")
    store.update_account_blob(conn, "garmin", "a@x.cz", "late rotation", secret)
    assert not store.account_exists(conn, "garmin", "a@x.cz")


def test_first_used_is_set_once_and_unknown_for_older_rows(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)     # a DB from before the column
    old.execute("CREATE TABLE tool_usage (adapter TEXT NOT NULL, account_key TEXT NOT NULL, tool TEXT NOT NULL, "
                "calls INTEGER NOT NULL DEFAULT 0, last_used TEXT, PRIMARY KEY (adapter, account_key, tool))")
    old.execute("INSERT INTO tool_usage VALUES ('garmin','me@x.cz','old',5,'2026-12-01 10:00:00')")
    old.execute("PRAGMA user_version = 2")
    old.commit()
    old.close()
    store.init_db(path).close()
    conn = store.init_db(path)      # a second start is a no-op
    store.upsert_account(conn, "garmin", "me@x.cz", "blob", SECRET)
    buf = store.UsageBuffer()
    for tool in ("old", "buffered"):
        buf.add("garmin", "me@x.cz", tool)
        buf.flush(conn)
    store.record_usage(conn, "garmin", "me@x.cz", "direct")
    first = lambda: dict(conn.execute("SELECT tool, first_used FROM tool_usage").fetchall())  # noqa: E731
    assert first()["old"] is None and first()["buffered"] and first()["direct"]
    conn.execute("UPDATE tool_usage SET first_used='2026-12-28 08:00:00' WHERE tool != 'old'")
    conn.commit()
    for tool in ("buffered", "direct"):
        buf.add("garmin", "me@x.cz", tool)
        store.record_usage(conn, "garmin", "me@x.cz", tool)
    buf.flush(conn)
    assert first() == {"old": None, "buffered": "2026-12-28 08:00:00", "direct": "2026-12-28 08:00:00"}
    assert conn.execute("SELECT calls FROM tool_usage WHERE tool='buffered'").fetchone()[0] == 3
    conn.close()
