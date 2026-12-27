import importlib.util
import pathlib

import pytest

from missingmcp import store

spec = importlib.util.spec_from_file_location(
    "adoption", pathlib.Path(__file__).parent.parent / "scripts" / "adoption.py")
adoption = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adoption)


def _use(conn, email, tool, days_ago):
    """days_ago None = used before first_used was recorded."""
    conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls, first_used) "
                 "VALUES ('garmin', ?, ?, 5, datetime('now', ?))",
                 (email, tool, None if days_ago is None else f"-{days_ago} days"))


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "gateway.db"
    conn = store.init_db(str(path))
    people = ["a@x.cz", "b@x.cz", "new@x.cz", "unsent@x.cz", "recent@x.cz"]
    for e in people:
        conn.execute("INSERT INTO accounts (adapter, account_key, blob_enc) VALUES ('garmin', ?, 'x')", (e,))
        if e != "new@x.cz":
            _use(conn, e, "get_activities", None)
            _use(conn, e, "initialize", None)
    store.create_campaign(conn, "news", "s", "b", "all", people)
    conn.execute("UPDATE campaign_sends SET status='sent', sent_at=datetime('now', '-35 days') "
                 "WHERE email != 'unsent@x.cz'")
    conn.execute("UPDATE campaign_sends SET sent_at=datetime('now', '-3 days') WHERE email='recent@x.cz'")
    conn.commit()
    yield str(path), conn
    conn.close()


def test_counts_only_what_came_after_the_mail(db, capsys):
    path, conn = db
    # someone with one topic is recommended sleep: a takes it, b picks something else
    _use(conn, "a@x.cz", "get_sleep_data", 20)
    _use(conn, "a@x.cz", "get_goals", 2)          # after a's 30 days
    _use(conn, "b@x.cz", "get_gear", 20)
    _use(conn, "new@x.cz", "get_sleep_data", 20)
    _use(conn, "unsent@x.cz", "get_sleep_data", 20)
    for ago in (40, 20, 19):
        conn.execute("INSERT INTO daily_activity VALUES ('garmin', 'a@x.cz', date('now', ?))", (f"-{ago} days",))
    conn.commit()
    adoption.main(["news", "--db", path])
    out = capsys.readouterr().out
    assert "mailed: 4, of them 30+ days ago: 3" in out
    assert "  new topic: 2 of 2 (100.0%)" in out
    assert "  recommended topic: 1 of 2 (50.0%)" in out
    assert "  first question ever: 1 of 1 (100.0%)" in out
    assert "  new tools per person: 1.00" in out
    assert "active days in 29 days: 0.3 before → 0.7 after" in out
    assert "  sleep: 1 of 2 (50.0%) | 0 of 0" in out
    assert "  gear: 0 of 0 | 1 of 2 (50.0%)" in out
    assert "days before it" not in out and "@" not in out


def test_compares_with_the_period_before_once_there_is_history(db, capsys):
    path, conn = db
    _use(conn, "a@x.cz", "get_goals", 90)
    _use(conn, "b@x.cz", "get_sleep_data", 50)
    conn.commit()
    adoption.main(["news", "--db", path])
    out = capsys.readouterr().out
    after, before = out.split("30 days before it:")
    assert "new topic: 0 of 2" in after
    assert "new topic: 1 of 2" in before


def test_too_early_and_unknown_campaign(db, capsys):
    adoption.main(["news", "--days", "60", "--db", db[0]])
    assert "too early" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        adoption.main(["nope", "--db", db[0]])
