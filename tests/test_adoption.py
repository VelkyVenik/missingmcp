import importlib.util
import os
import pathlib
import stat

import pytest

from missingmcp import store

spec = importlib.util.spec_from_file_location(
    "adoption", pathlib.Path(__file__).parent.parent / "scripts" / "adoption.py")
adoption = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adoption)


def _use(conn, email, *tools):
    for tool in tools:
        conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls, last_used) "
                     "VALUES ('garmin', ?, ?, 5, datetime('now'))", (email, tool))
    conn.commit()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "gateway.db"
    conn = store.init_db(str(path))
    people = ["a@x.cz", "b@x.cz", "new@x.cz", "unsent@x.cz"]
    for e in people:
        conn.execute("INSERT INTO accounts (adapter, account_key, blob_enc) VALUES ('garmin', ?, 'x')", (e,))
    for e in ("a@x.cz", "b@x.cz", "unsent@x.cz"):
        _use(conn, e, "get_activities", "initialize")
    conn.execute("INSERT INTO daily_activity VALUES ('garmin', 'a@x.cz', date('now', '-1 day'))")
    conn.execute("INSERT INTO daily_activity VALUES ('garmin', 'a@x.cz', date('now', '-40 days'))")
    cid = store.create_campaign(conn, "news", "s", "b", "all", people)
    conn.execute("UPDATE campaign_sends SET status='sent' WHERE email != 'unsent@x.cz'")
    conn.commit()
    assert cid
    yield path, conn
    conn.close()


def test_snapshot_then_compare(db, capsys):
    path, conn = db
    adoption.main(["snapshot", "news", "--db", str(path)])
    # newcomers are recommended sleep first: a takes it, b takes something else
    _use(conn, "a@x.cz", "get_sleep_data")
    _use(conn, "b@x.cz", "get_gear")
    _use(conn, "new@x.cz", "get_sleep_data")
    _use(conn, "unsent@x.cz", "get_sleep_data")
    capsys.readouterr()
    adoption.main(["compare", "news", "--db", str(path)])
    out = capsys.readouterr().out
    assert "in both states: 3" in out
    assert "picked up a new topic: 2 of 2" in out
    assert "took up the recommended topic: 1 of 2" in out
    assert "asked for the first time ever: 1 of 1" in out
    assert "tools used per person: 1.0 → 2.0" in out
    assert "active days in 30 days: 0.5 → 0.5" in out
    assert "sleep: 1 of 2 (50.0%) | 0 of 0" in out
    assert "gear: 0 of 0 | 1 of 2 (50.0%)" in out
    assert "@" not in out


def test_snapshot_is_private_and_never_overwritten(db):
    path, _ = db
    adoption.main(["snapshot", "news", "--db", str(path)])
    snap = path.parent / "snapshots" / "news.db"
    assert stat.S_IMODE(os.stat(snap).st_mode) == 0o600
    raw = snap.read_bytes()
    assert b"x.cz" not in raw
    with pytest.raises(SystemExit):
        adoption.main(["snapshot", "news", "--db", str(path)])
    assert snap.read_bytes() == raw


def test_compare_needs_a_snapshot(db):
    with pytest.raises(SystemExit):
        adoption.main(["compare", "news", "--db", str(db[0])])
    with pytest.raises(SystemExit):
        adoption.main(["snapshot", "../news", "--db", str(db[0])])
